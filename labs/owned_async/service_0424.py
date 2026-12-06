"""Standalone owned Chromium fixture service. No external targets or model calls."""
import asyncio
import hmac
import json
import logging
import os
import re
import tempfile
import time
from pathlib import Path
from aiohttp import web
from labs.owned_async.browser import LocalBrowser
from labs.owned_async.dynamic_pool import DynamicPool
from labs.owned_async.engine import Dispatcher, Busy, StageTimeout
from labs.owned_async.idempotency import Registry, Conflict, RegistryFull
from labs.owned_async.memory_budget import memory_ratio
from labs.owned_async.scaling import plan, cpu_budget, memory_budget

VERSION = "0.4.24-fifo-lab"
MODEL = "owned-fixture"
HTML = """<!doctype html><meta charset=utf-8><main id="ready">owned fixture</main>
<script>window.fixtureStart=()=>{window.first=new Promise(r=>setTimeout(()=>r('fixture'),100));
window.done=new Promise(r=>setTimeout(()=>r('fixture-ok'),250));};</script>"""
ID = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")


def number(name, default, lo, hi, kind=int):
    value = kind(os.getenv("KESTREL_" + name, str(default)))
    if not lo <= value <= hi:
        raise ValueError("invalid setting: " + name)
    return value


def settings():
    worker_value=os.getenv("KESTREL_WORKERS","auto").lower()
    requested=None if worker_value=="auto" else number("WORKERS",2,1,12)
    high=number("MEMORY_HIGH", .8, .2, .95, float)
    sizing=plan(requested=requested,max_workers=number("MAX_WORKERS",8,1,12),
                min_workers=number("MIN_WORKERS",1,1,12),
                max_tabs=number("MAX_TABS",6,2,12),warm=number("WARM_SPARES",1,1,3),
                memory_high=high,reserve_mib=number("MEMORY_RESERVE_MB",320,128,4096),
                per_tab_mib=number("MEMORY_PER_TAB_MB",128,64,1024),
                workers_per_cpu=number("WORKERS_PER_CPU",2,1,4,float),
                cpu_limit=cpu_budget(),ram_limit=memory_budget())
    return dict(
        **sizing,
        queue_limit=number("QUEUE_LIMIT", 8, 1, 64),
        queue_timeout=number("QUEUE_TIMEOUT", 15, 1, 120, float),
        ttl=number("SESSION_TTL", 300, 10, 3600, float),
        delay=number("WARM_DELAY", .8, 0, 30, float),
        memory_high=high,
        pool_timeout=number("POOL_TIMEOUT", 15, 1, 120, float),
        write_timeout=number("WRITE_TIMEOUT", 5, 1, 30, float),
        stages={name: number(name.upper()+"_TIMEOUT", default, 1, 120, float)
                for name, default in (("attach",5),("navigation",10),("validation",3),
                                      ("submission",3),("first_content",3),("completion",5))}
    )


def error(status, code):
    return web.json_response({"error":{"type":code,"message":code}}, status=status)


def make_app(key, cfg, browser, pool, engine):
    registry = Registry(limit=1024, ttl=max(600, cfg["ttl"]))
    app = web.Application(client_max_size=16*1024)

    async def health(_):
        ready = not pool.closed and not engine.closed and browser.cdp.healthy
        return web.json_response({"version":VERSION,"scope":"owned-fixture","ready":ready},
                                 status=200 if ready else 503)

    async def metrics(req):
        if not hmac.compare_digest(req.headers.get("Authorization","").encode(), b"Bearer "+key):
            return error(401,"unauthorized")
        return web.json_response({"scope":"owned-fixture",**engine.status(),
            "max_tabs":pool.capacity,"active_tabs":len(browser.tabs),"leased_tabs":len(pool.leased),
            "warm_spares":len(pool.spares),"owned_sessions":len(pool.owners),
            "peak_tabs":pool.peak_tabs,"peak_leased_tabs":pool.peak_leased,"memory_ratio":memory_ratio(),"pool_pressure":pool.pressure,
            "cpu_limit":cfg["cpu_limit"],"ram_limit_bytes":cfg["ram_limit_bytes"],
            "memory_tab_cap":cfg["memory_tab_cap"],"cpu_worker_cap":cfg["cpu_worker_cap"],
            "requested_workers":cfg["requested_workers"]})

    async def completion(req):
        if not hmac.compare_digest(req.headers.get("Authorization","").encode(), b"Bearer "+key):
            return error(401,"unauthorized")
        if pool.closed or not browser.cdp.healthy:
            return error(503,"browser_unavailable")
        try:
            payload = await req.json()
        except (ValueError, TypeError):
            return error(400,"invalid_json")
        if not isinstance(payload,dict) or payload.get("model") != MODEL:
            return error(400,"fixture_model_required")
        session, rid = payload.get("session"), payload.get("request_id")
        if not all(isinstance(v,str) and ID.fullmatch(v) for v in (session,rid)):
            return error(400,"invalid_identifier")
        stream = payload.get("stream",False)
        if not isinstance(stream,bool):
            return error(400,"invalid_stream")
        # A deployment has one principal and one secret; never accept an identity from the client.
        principal = "owned-fixture-principal"
        try:
            reservation = registry.reserve(principal,session,rid)
        except Conflict:
            return error(409,"duplicate_request")
        except RegistryFull:
            return error(429,"registry_full")
        response = web.StreamResponse(headers={"Content-Type":"text/event-stream",
                                               "Cache-Control":"no-cache"})
        started = False
        created = int(time.time())
        response_id = "chatcmpl-" + os.urandom(16).hex()

        def chunk(delta, finish=None):
            return {"id":response_id,"object":"chat.completion.chunk","created":created,
                    "model":MODEL,"choices":[{"index":0,"delta":delta,"finish_reason":finish}]}

        async def send(value):
            nonlocal started
            async with asyncio.timeout(cfg["write_timeout"]):
                if not started:
                    await response.prepare(req)
                    started = True
                await response.write(("data: "+(value if isinstance(value,str) else json.dumps(value))+"\n\n").encode())

        async def run(job):
            job.timeouts = cfg["stages"]
            job.phase = "pool_acquisition"
            t = time.monotonic()
            async with pool.lease(session=(principal,session),timeout=cfg["pool_timeout"]) as (_,tid):
                job.metrics["pool_acquisition_ms"] = round((time.monotonic()-t)*1000,3)
                async def emit(delta):
                    job.phase = "stream_write"
                    if "streaming_ttft_ms" not in job.metrics:
                        await send(chunk({"role":"assistant","content":delta}))
                        job.metrics["streaming_ttft_ms"] = round((time.monotonic()-job.created)*1000,3)
                    else:
                        await send(chunk({"content":delta}))
                try:
                    result = await browser.work(tid,job,emit=emit if stream else None)
                    if stream:
                        await send(chunk({},"stop"))
                        await send("[DONE]")
                        async with asyncio.timeout(cfg["write_timeout"]):
                            await response.write_eof()
                    return result
                finally:
                    job.metrics.update(active_tabs=len(browser.tabs),
                                       warm_spares=len(pool.spares),
                                       warm_preparing=pool.creating,
                                       memory_pressure=pool.pressure)
        try:
            result,_ = await engine.submit(session,run)
            if stream:
                return response
            return web.json_response({"id":response_id,"object":"chat.completion","created":created,
                                      "model":MODEL,"choices":[{"index":0,"message":{"role":"assistant","content":result},
                                                               "finish_reason":"stop"}]})
        except Busy:
            status,code = 429,"queue_full"
        except (TimeoutError,StageTimeout):
            status,code = 504,"stage_timeout"
        except (ConnectionError,asyncio.CancelledError):
            raise
        except Exception:
            status,code = 503,"fixture_unavailable"
        finally:
            registry.finish(reservation)
        if started:
            # Headers are already committed. Signal failure, not a successful finish.
            try:
                await send({"error":{"type":code,"message":code}})
                async with asyncio.timeout(cfg["write_timeout"]):
                    await response.write_eof()
            except (ConnectionError,TimeoutError):
                pass
            return response
        return error(status,code)

    app.router.add_get("/healthz",health)
    app.router.add_get("/metrics",metrics)
    app.router.add_post("/v1/chat/completions",completion)
    return app


async def serve():
    cfg = settings()
    if cfg["warm"] >= cfg["capacity"] or cfg["workers"] > cfg["capacity"]:
        raise ValueError("invalid pool limits")
    key = Path(os.environ["KESTREL_KEY_FILE"]).read_bytes().strip()
    if len(key)<32 or len(key)>256 or any(c<33 or c>126 for c in key):
        raise ValueError("invalid fixture key")
    with tempfile.TemporaryDirectory(prefix="kestrel-owned-") as directory:
        path=Path(directory)
        (path/"fixture.html").write_text(HTML)
        browser=LocalBrowser(path)
        pool=None
        try:
            await browser.start()
            pool=DynamicPool(browser,capacity=cfg["capacity"],idle_seconds=cfg["ttl"],
                             memory_ratio=memory_ratio,high=cfg["memory_high"],
                             low=cfg["memory_high"]*.8,warm_spares=cfg["warm"],prepare_delay=cfg["delay"])
            logging.info("Fixture resource plan: %s",json.dumps({k:cfg[k] for k in ("workers","min_workers","capacity","cpu_limit","ram_limit_bytes","requested_workers")}))
            async with Dispatcher(workers=cfg["workers"],queue_limit=cfg["queue_limit"],
                                  queue_timeout=cfg["queue_timeout"],min_workers=cfg["min_workers"],
                                  pressure=memory_ratio,high=cfg["memory_high"],low=cfg["memory_high"]*.8) as engine:
                await pool.wait_ready(timeout=30)
                runner=web.AppRunner(make_app(key,cfg,browser,pool,engine),access_log=None,
                                     handler_cancellation=True,shutdown_timeout=10)
                try:
                    await runner.setup()
                    await web.TCPSite(runner,"127.0.0.1",8080).start()
                    stopped=asyncio.Event()
                    import signal
                    loop=asyncio.get_running_loop()
                    for sig in (signal.SIGTERM,signal.SIGINT):
                        loop.add_signal_handler(sig,stopped.set)
                    await stopped.wait()
                finally:
                    await runner.cleanup()
        finally:
            try:
                if pool is not None:
                    await pool.close()
            finally:
                await browser.stop()


if __name__=="__main__":
    level=os.getenv("KESTREL_LOG_LEVEL","INFO").upper()
    if level not in {"DEBUG","INFO","WARNING","ERROR","CRITICAL"}:
        raise ValueError("invalid logging level")
    logging.basicConfig(level=level,format="%(message)s")
    asyncio.run(serve())
