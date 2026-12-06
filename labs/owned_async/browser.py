"""Chromium adapter restricted to an owned local fixture. No external URL input."""
import asyncio, time
from labs.owned_async.local_pipe import Pipe

class LocalBrowser:
    def __init__(self,path):
        self.path=path
        self.tabs={}
        self.contexts={}
        self.cdp=Pipe()
        self.navigations=0
    async def start(self):
        await self.cdp.start(self.path/"profile")
    async def create(self,slot):
        ctx=(await self.cdp.cmd("Target.createBrowserContext"))["browserContextId"]
        try:
            tid=(await self.cdp.cmd("Target.createTarget",{"url":"about:blank","browserContextId":ctx}))["targetId"]
        except BaseException:
            await self.cdp.cmd("Target.disposeBrowserContext",{"browserContextId":ctx})
            raise
        self.contexts[slot]=ctx
        self.tabs[slot]=(tid,tid)
    async def drop(self,slot):
        if slot not in self.tabs: return
        await self.cdp.cmd("Target.disposeBrowserContext",{"browserContextId":self.contexts[slot]})
        self.tabs.pop(slot)
        self.contexts.pop(slot)
    async def prepare(self,slot):
        tid=self.tabs[slot][1]
        sid=(await self.cdp.cmd("Target.attachToTarget",{"targetId":tid,"flatten":True}))["sessionId"]
        q=self.cdp.events[sid]=asyncio.Queue()
        try:
            await self.cdp.cmd("Page.enable",sid=sid)
            r=await self.cdp.cmd("Page.navigate",{"url":(self.path/"fixture.html").as_uri()},sid=sid)
            if r.get("errorText"): raise RuntimeError("prepare navigation failed")
            if "loaderId" in r:
                async with asyncio.timeout(8):
                    while (await q.get()).get("method")!="Page.loadEventFired": pass
            r=await self.cdp.cmd("Runtime.evaluate",{"expression":"!!document.querySelector(\"#ready\")","returnByValue":True},sid=sid)
            if r["result"].get("value") is not True: raise RuntimeError("fixture not ready")
            self.navigations+=1
        finally:
            self.cdp.events.pop(sid,None)
            await self.cdp.cmd("Target.detachFromTarget",{"sessionId":sid},timeout=3)
    async def work(self,tid,job,emit=None):
        # All URLs and scripts are constant and owned by this harness.
        url=(self.path/"fixture.html").as_uri()
        sid=(await job.stage("attach",5,lambda:self.cdp.cmd("Target.attachToTarget",{"targetId":tid,"flatten":True})))["sessionId"]
        q=self.cdp.events[sid]=asyncio.Queue()
        async def cmd(method,params=None):
            t=time.monotonic()
            try: return await self.cdp.cmd(method,params,sid)
            finally: job.metrics["cdp_latency_ms"]=round(job.metrics.get("cdp_latency_ms",0)+(time.monotonic()-t)*1000,3)
        async def evaluate(expr,await_promise=False):
            r=await cmd("Runtime.evaluate",{"expression":expr,"returnByValue":True,"awaitPromise":await_promise})
            if "exceptionDetails" in r: raise RuntimeError("fixture evaluation failed")
            return r["result"].get("value")
        async def navigate():
            await cmd("Page.enable")
            if await evaluate("location.href")!=url:
                r=await cmd("Page.navigate",{"url":url})
                if r.get("errorText"): raise RuntimeError("fixture navigation failed")
                if "loaderId" in r:
                    while (await q.get()).get("method")!="Page.loadEventFired": pass
                self.navigations+=1
        async def validate():
            if await evaluate("location.href")!=url or not await evaluate("!!document.querySelector('#ready')"):
                raise RuntimeError("fixture not ready")
        try:
            await job.stage("navigation",10,navigate)
            await job.stage("validation",3,validate)
            job.status="submitting"
            # One mutation only. A timeout is ambiguous and never replayed.
            await job.stage("submission",3,lambda:evaluate("window.fixtureStart(); true"))
            job.status="submitted"
            first=await job.stage("first_content",3,lambda:evaluate("window.first",True))
            job.first()
            if emit is not None:
                if not isinstance(first,str) or not first or not "fixture-ok".startswith(first):
                    raise RuntimeError("invalid fixture prefix")
                await emit(first)
            result=await job.stage("completion",5,lambda:evaluate("window.done",True))
            if result!="fixture-ok": raise RuntimeError("fixture result mismatch")
            job.status="completed"
            if emit is not None:
                if not result.startswith(first): raise RuntimeError("fixture prefix changed")
                if result[len(first):]: await emit(result[len(first):])
            return result
        finally:
            self.cdp.events.pop(sid,None)
            await self.cdp.cmd("Target.detachFromTarget",{"sessionId":sid},timeout=3)
    async def stop(self):
        await self.cdp.stop()
