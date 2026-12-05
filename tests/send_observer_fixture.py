"""Isolated browser fixture: measures only readiness detection, not a model."""
import asyncio,json,math,os,shutil,tempfile
import websockets
from aiohttp import ClientSession
from chatgpt_web2api.chatgpt_dom import ChatGPTDom
from chatgpt_web2api.cdp_driver import CDPJSError

DELAYS=[25,55,90,125,160,195,230,265,280,340]
def stats(a):
    s=sorted(a)
    return {"n":len(s),"p50":round(s[math.ceil(.5*len(s))-1],3),"p95":round(s[math.ceil(.95*len(s))-1],3)}
async def main():
    profile=tempfile.mkdtemp()
    chrome=await asyncio.create_subprocess_exec(shutil.which("chromium"),"--headless","--no-sandbox","--disable-dev-shm-usage","--remote-debugging-port=9223","--user-data-dir="+profile,"about:blank",stdout=asyncio.subprocess.DEVNULL,stderr=asyncio.subprocess.DEVNULL)
    try:
        async with ClientSession() as http:
            for _ in range(50):
                try:
                    async with http.get("http://127.0.0.1:9223/json/list") as r: pages=await r.json()
                    break
                except Exception: await asyncio.sleep(.2)
            else: raise RuntimeError("Browser not ready")
        async with websockets.connect(next(x["webSocketDebuggerUrl"] for x in pages if x["type"]=="page")) as ws:
            class Driver:
                def __init__(self):self.mid=0;self.calls=0;self._breakers=None
                async def _cdp(self,method,params,timeout=5,_retry=False):
                    self.mid+=1;self.calls+=1
                    await ws.send(json.dumps(dict(id=self.mid,method=method,params=params)))
                    async with asyncio.timeout(timeout):
                        while True:
                            m=json.loads(await ws.recv())
                            if m.get("id")==self.mid:return m
                async def _js_strict(self,expr,timeout=15):
                    m=await self._cdp("Runtime.evaluate",dict(expression=expr,returnByValue=True,awaitPromise=True),timeout=timeout)
                    if "error" in m or "exceptionDetails" in m.get("result",{}):raise CDPJSError(str(m.get("result",{}).get("exceptionDetails",m.get("error"))))
                    return m.get("result",{}).get("result",{}).get("value")
                async def _js_with_data_strict(self,expr,data,timeout=15):
                    return await self._js_strict(f"((__D)=>({expr}))({json.dumps(data)})",timeout)
            d=Driver();dom=ChatGPTDom(d)
            html='<form><div id="prompt-textarea" role="textbox" contenteditable="true">fixture</div><button type="button" data-testid="send-button" disabled>Send</button></form>'
            out={}
            for mode in ("0","1"):
                os.environ["KESTREL_SEND_READY_OBSERVER"]=mode
                os.environ["W2A_DOM_FUNCTION_SEND"]="0";os.environ["W2A_STANDARD_SUBMIT"]="0"
                delays=[];calls=[]
                for delay in DELAYS:
                    await d._js_strict("(()=>{document.body.innerHTML="+json.dumps(html)+";window.fixtureClicks=0;window.fixtureEnabled=null;window.fixtureClickAt=null;const b=document.querySelector('button');b.addEventListener('click',()=>{window.fixtureClicks++;window.fixtureClickAt=performance.now()});setTimeout(()=>{b.disabled=false;window.fixtureEnabled=performance.now()},"+str(delay)+");return true})()")
                    before=d.calls
                    await dom.click_send()
                    calls.append(d.calls-before)
                    row=await d._js_strict("({clicks:window.fixtureClicks,lag:window.fixtureClickAt-window.fixtureEnabled})")
                    assert row["clicks"]==1 and row["lag"]>=0,row
                    delays.append(row["lag"])
                out["observer" if mode=="1" else "polling"]={"ready_to_click_ms":stats(delays),"cdp_calls":stats(calls),"samples_ms":[round(x,3) for x in delays]}
            print(json.dumps(out,indent=2))
    finally:
        chrome.terminate();await chrome.wait();shutil.rmtree(profile,ignore_errors=True)
if __name__=="__main__":asyncio.run(main())
