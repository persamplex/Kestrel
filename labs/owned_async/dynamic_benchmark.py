"""Loopback HTTP -> async dispatcher -> owned Chromium fixture, no internet."""
import asyncio, json, logging, math, secrets, statistics, tempfile, time
from pathlib import Path
from aiohttp import web, ClientSession, ClientTimeout
from labs.owned_async.engine import Dispatcher, Busy, StageTimeout, resources
from labs.owned_async.dynamic_pool import DynamicPool
from labs.owned_async.idempotency import Registry, Conflict, RegistryFull
from labs.owned_async.memory_budget import memory_ratio
from labs.owned_async.browser import LocalBrowser

HTML="""<!doctype html><main id="ready">owned fixture</main><output id="result"></output>
<script>window.fixtureStart=()=>{document.querySelector('#result').textContent='';
window.first=new Promise(r=>setTimeout(()=>{document.querySelector('#result').textContent='first';r('first')},100));
window.done=new Promise(r=>setTimeout(()=>{document.querySelector('#result').textContent='fixture-ok';r('fixture-ok')},250));};</script>"""

def pct(x,p):
    return round(sorted(x)[max(0,math.ceil(p*len(x))-1)],2) if x else None

async def scenario(n, warm_spares=1, prepare_delay=0):
    key=secrets.token_urlsafe(32)
    samples=[]; stop=asyncio.Event()
    with tempfile.TemporaryDirectory() as d:
        path=Path(d); (path/"fixture.html").write_text(HTML)
        browser=LocalBrowser(path)
        await browser.start()
        pool=DynamicPool(browser,capacity=12,idle_seconds=300,memory_ratio=memory_ratio,warm_spares=warm_spares,prepare_delay=prepare_delay)
        await pool.wait_ready()
        async def sample():
            while not stop.is_set():
                samples.append(resources())
                await asyncio.sleep(.05)
        monitor=asyncio.create_task(sample())
        before=resources()
        runner=None
        try:
            async with Dispatcher(workers=2,queue_limit=10,queue_timeout=30) as engine:
                registry=Registry()
                async def handler(req):
                    import hmac
                    if not hmac.compare_digest(req.headers.get("Authorization",""),"Bearer "+key):
                        return web.Response(status=401)
                    payload=await req.json()
                    session=payload.get("session")
                    if not isinstance(session,str) or not session.isdecimal() or len(session)>3:
                        return web.Response(status=400)
                    rid=payload.get("request_id")
                    if not isinstance(rid,str) or not 1<=len(rid)<=128:
                        return web.Response(status=400)
                    try: reservation=registry.reserve("fixture-principal",session,rid)
                    except Conflict: return web.Response(status=409)
                    except RegistryFull: return web.Response(status=429)
                    async def run(job):
                        job.phase="pool"
                        t=time.monotonic()
                        async with pool.lease(timeout=15,session=("fixture-principal",session)) as (_,tid):
                            job.metrics["pool_wait_ms"]=round((time.monotonic()-t)*1000,3)
                            return await browser.work(tid,job)
                    try:
                        result,metrics=await engine.submit(session,run)
                        return web.json_response({"result":result,"metrics":metrics})
                    except Busy: return web.Response(status=429)
                    except (TimeoutError,StageTimeout): return web.Response(status=504)
                    except Exception: return web.Response(status=500)
                    finally: registry.finish(reservation)
                app=web.Application(client_max_size=1024)
                app.router.add_post("/fixture",handler)
                runner=web.AppRunner(app,access_log=None,handler_cancellation=True)
                await runner.setup()
                site=web.TCPSite(runner,"127.0.0.1",0)
                await site.start()
                port=site._server.sockets[0].getsockname()[1]
                async with ClientSession(timeout=ClientTimeout(total=50)) as client:
                    url=f"http://127.0.0.1:{port}/fixture"
                    async with client.post(url,json={"session":"0"}) as r: assert r.status==401
                    last_ids={}
                    async def request(i):
                        last_ids[i]=secrets.token_hex(16)
                        t=time.monotonic()
                        try:
                            async with client.post(url,json={"session":str(i),"request_id":last_ids[i]},headers={"Authorization":"Bearer "+key}) as r:
                                if r.status!=200: return {"error":str(r.status)}
                                obj=await r.json()
                                if obj["result"]!="fixture-ok": return {"error":"bad result"}
                                return {"total":(time.monotonic()-t)*1000,"first":obj["metrics"]["time_to_first_content_ms"]}
                        except Exception as e: return {"error":type(e).__name__}
                    waves=[]
                    for wave in ("cold","repeat"):
                        rows=await asyncio.gather(*(request(i) for i in range(n)))
                        ok=[r for r in rows if "total" in r]
                        waves.append({"wave":wave,"success":len(ok),"requests":n,
                          "errors":[r["error"] for r in rows if "error" in r],
                          "p50_ms":pct([r["total"] for r in ok],.5),"p95_ms":pct([r["total"] for r in ok],.95),
                          "first_p50_ms":pct([r["first"] for r in ok],.5),"first_p95_ms":pct([r["first"] for r in ok],.95)})
                    async with client.post(url,json={"session":"0","request_id":last_ids[0]},headers={"Authorization":"Bearer "+key}) as r:
                        duplicate_http=r.status
                        assert duplicate_http==409
                await pool.wait_ready()
                pool_snapshot=dict(duplicate_http=duplicate_http,retained=len(pool.owners),spare=pool.spare is not None,peak_tabs=pool.peak_tabs,session_hits=pool.hits,warm_hits=pool.warm_hits,evictions_before_shutdown=pool.evictions,prepare_failures=pool.prepare_failures)
                await runner.cleanup(); runner=None
        finally:
            if runner: await runner.cleanup()
            await pool.close()
            stop.set(); await monitor
            await browser.stop()
        after=resources()
        return {**pool_snapshot,"concurrency":n,"warm_spares":warm_spares,"prepare_delay":prepare_delay,"waves":waves,"navigations":browser.navigations,"evictions":pool.evictions,
          "peak_mib":round(max([s["ram_bytes"] or 0 for s in samples]+[before["ram_bytes"] or 0])/1048576,1),
          "cpu_seconds":round((after["cpu_usage_usec"]-before["cpu_usage_usec"])/1e6,3)}

async def main():
    for n in (1,3,5,10):
        print(json.dumps(await scenario(n)),flush=True)
if __name__=="__main__":
    logging.basicConfig(level=logging.INFO,format="%(message)s")
    asyncio.run(main())
