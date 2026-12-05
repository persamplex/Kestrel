"""Loopback-only Chromium experiment; no external model or account."""
import asyncio, json, math, os, shutil, tempfile, time
from types import SimpleNamespace
from aiohttp import web, ClientSession
import websockets
from chatgpt_web2api.completion_detector import CompletionDetector
from chatgpt_web2api.cdp_driver import CDPJSError, RateLimitError

DELAYS = [55,90,125,160,195,230,265,300,330,340]

def stats(xs):
    a=sorted(xs)
    return {"n":len(a),"p50":round(a[math.ceil(.5*len(a))-1],3),"p95":round(a[math.ceil(.95*len(a))-1],3)}

async def main():
    app=web.Application()
    app.router.add_get('/{tail:.*}',lambda req:web.Response(text='<html><body></body></html>',content_type='text/html'))
    runner=web.AppRunner(app);await runner.setup();await web.TCPSite(runner,'127.0.0.1',8888).start()
    profile=tempfile.mkdtemp()
    chrome=await asyncio.create_subprocess_exec(shutil.which('chromium'),'--headless','--no-sandbox','--disable-dev-shm-usage','--remote-debugging-port=9223','--user-data-dir='+profile,'about:blank',stdout=asyncio.subprocess.DEVNULL,stderr=asyncio.subprocess.DEVNULL)
    try:
        async with ClientSession() as http:
            for _ in range(50):
                try:
                    async with http.get('http://127.0.0.1:9223/json/list') as r: pages=await r.json()
                    break
                except Exception: await asyncio.sleep(.2)
            else: raise RuntimeError("Browser not ready")
        async with websockets.connect(next(x['webSocketDebuggerUrl'] for x in pages if x['type']=='page')) as ws:
            class Driver:
                def __init__(self): self.mid=0;self.calls=0
                async def call(self,method,params):
                    self.mid+=1;await ws.send(json.dumps(dict(id=self.mid,method=method,params=params)))
                    async with asyncio.timeout(5):
                        while True:
                            m=json.loads(await ws.recv())
                            if m.get('id')==self.mid:
                                if 'error' in m or 'exceptionDetails' in m.get('result',{}):raise CDPJSError(str(m))
                                return m.get('result',{})
                async def _js_strict(self,expr,timeout=15):
                    self.calls+=1
                    return (await self.call('Runtime.evaluate',dict(expression=expr,returnByValue=True,awaitPromise=True))).get('result',{}).get('value')
            d=Driver()
            await d.call('Page.navigate',{'url':'http://127.0.0.1:8888/c/fixture'})
            for _ in range(30):
                if await d._js_strict('location.pathname')=='/c/fixture':break
                await asyncio.sleep(.1)
            doc=await d._js_strict('performance.timeOrigin')
            def baseline():
                return dict(path='/c/fixture',origin='http://127.0.0.1:8888',document=doc,temporary=False,keys=['old'])
            html='<main><div data-turn-key="fresh"><div id="state" data-talvt-turn-state="streaming"><div data-message-author-role="user" data-message-id="u1">fixture prompt</div><div data-chatgpt-assistant-response><div id="answer" data-response-body></div></div></div></div></main>'
            async def setup(delay, action):
                await d._js_strict("history.replaceState(null,'','/c/fixture'); document.body.innerHTML="+json.dumps(html)+";window.fixtureChanged=null;setTimeout(()=>{"+action+";window.fixtureChanged=performance.now()},"+str(delay)+");true")
            async def collect():
                result=[]
                async for c in CompletionDetector(d).stream_until_complete(initial_count=0,timeout=2,turn_anchor=None,dom_baseline=baseline(),prompt="fixture prompt"):
                    result.append(c.delta)
                return ''.join(result)
            out={}
            for mode in ('0','1'):
                os.environ["KESTREL_REFLEX"]=mode
                latency=[];calls=[]
                for delay in DELAYS:
                    await setup(delay,"document.querySelector('#answer').textContent='PONG';document.querySelector('#state').dataset.talvtTurnState='complete'")
                    before=d.calls
                    assert await collect()=='PONG'
                    calls.append(d.calls-before)
                    latency.append(await d._js_strict("performance.now()-window.fixtureChanged"))
                out["reflex" if mode=='1' else "polling"]={"detection_ms":stats(latency),"cdp_calls":stats(calls),"samples_ms":[round(x,3) for x in latency]}
            # Both modes must reject route drift, and must preserve throttling.
            for mode in ('0','1'):
                os.environ["KESTREL_REFLEX"]=mode
                await setup(90,"document.body.insertAdjacentHTML('afterbegin','<div>Too many requests</div>')")
                try:
                    await collect()
                    raise AssertionError("rate limit missed")
                except RateLimitError: pass
                await setup(90,"history.replaceState(null,'','/c/different')")
                try:
                    await collect()
                    raise AssertionError("route drift missed")
                except RuntimeError as e:
                    assert "active conversation changed" in str(e)
                await setup(90,"document.querySelector('#answer').textContent='PONG';document.querySelector('#state').dataset.talvtTurnState='complete'")
                assert await collect()=='PONG'
            os.environ["KESTREL_REFLEX"]="1"
            # Streaming content must be emitted in order without dropping text.
            await setup(65,"document.querySelector('#answer').textContent='HELLO'")
            await d._js_strict("setTimeout(()=>{document.querySelector('#answer').textContent='HELLO WORLD'},180);setTimeout(()=>{document.querySelector('#state').dataset.talvtTurnState='complete'},320);true")
            assert await collect() == "HELLO WORLD"
            # An already-emitted prefix must never silently be overwritten.
            await setup(65,"document.querySelector('#answer').textContent='FIRST'")
            await d._js_strict("setTimeout(()=>{document.querySelector('#answer').textContent='SECOND';document.querySelector('#state').dataset.talvtTurnState='complete'},220);true")
            try:
                await collect()
                raise AssertionError("unexpected accepted rewrite")
            except RuntimeError as e:
                assert "after a delta was emitted" in str(e)
            # A different prompt must not be accepted as our response.
            await setup(65,"document.querySelector('[data-message-author-role=user]').textContent='other prompt';document.querySelector('#answer').textContent='WRONG';document.querySelector('#state').dataset.talvtTurnState='complete'")
            from chatgpt_web2api.cdp_driver import GenerationStuckError
            # Change identity before collection, then confirm the unrelated turn is rejected.
            await asyncio.sleep(.10)
            try:
                await collect()
                raise AssertionError("unexpected accepted wrong prompt")
            except GenerationStuckError: pass
            out["guards"] = {"rate_limit": "pass", "route_drift": "pass", "stream_order": "pass", "rewrite_rejected": "pass", "wrong_prompt_rejected": "pass"}
            print(json.dumps(out,indent=2))
    finally:
        chrome.terminate();await chrome.wait();await runner.cleanup();shutil.rmtree(profile,ignore_errors=True)
if __name__=='__main__': asyncio.run(main())
