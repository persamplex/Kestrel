"""Passive, request-scoped observation of saved-conversation hydration.

This observes only the browser's own GET requests, never issues an API fetch,
reads a response body, captures credentials, or retries a rate-limited route.
"""
import asyncio
import math
import time
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit


def retry_seconds(headers, default=60):
    # Honor both HTTP Retry-After formats. Do not shorten upstream cooldown.
    value=next((v for k,v in headers.items() if isinstance(k,str) and k.lower()=="retry-after"),None) if isinstance(headers,dict) else None
    if isinstance(value,(str,int,float)) and not isinstance(value,bool):
        try:
            if isinstance(value,str) and not value.strip().isdigit():
                seconds=parsedate_to_datetime(value).timestamp()-time.time()
            else:seconds=float(value)
            if math.isfinite(seconds):return max(1,math.ceil(seconds))
        except (ValueError,TypeError,OverflowError,AttributeError):pass
    return default


class NavigationWatch:
    def __init__(self,driver,cid):
        self.driver=driver
        self.cid=cid
        self.target=driver.target_id
        self.socket=driver._ws
        self.armed=False
        self.requests={}
        self.status=None
        self.retry_after=None
        self.failure=asyncio.Event()

    def active(self):
        return (self.armed and self.driver.target_id==self.target
                and self.driver._ws is self.socket)

    def arm(self):
        self.armed=True

    def close(self):
        self.armed=False
        self.requests.clear()

    def kind(self,url):
        if not isinstance(url,str):return None
        try:u=urlsplit(url)
        except ValueError:return None
        if u.scheme!="https" or u.netloc!="chatgpt.com":return None
        path=u.path.rstrip("/")
        if path in ("/backend-api/conversation/"+self.cid,
                    "/backend-api/f/conversation/"+self.cid):
            return "conversation_fetch"
        if path=="/c/"+self.cid:return "document"
        return None

    def request(self,msg):
        if not self.active():return
        p=msg.get("params") or {};r=p.get("request") or {};i=p.get("requestId")
        kind=self.kind(r.get("url"))
        if isinstance(i,str) and r.get("method")=="GET" and kind:
            if len(self.requests)>=32:self.requests.pop(next(iter(self.requests)))
            self.requests[i]=kind

    def response(self,msg):
        if not self.active():return
        p=msg.get("params") or {};r=p.get("response") or {}
        kind=self.requests.get(p.get("requestId"))
        if not kind or self.kind(r.get("url"))!=kind:return
        status=r.get("status")
        if status not in (401,403,404,410,429):return
        # A rate-limit observation must survive any subsequent successful
        # automatic browser GET. Never use a later response to bypass it.
        if self.status==429:return
        if self.status is not None and status!=429:return
        self.status=int(status)
        self.failed_kind=kind
        if status==429:self.retry_after=retry_seconds(r.get("headers"))
        self.failure.set()

    def check(self):
        if self.status is None:return
        from .cdp_driver import RateLimitError,AuthExpiredError
        from .kestrel import audit_event
        audit_event("navigation_upstream_error",http_status=self.status,
                    kind=self.failed_kind,retry_after=self.retry_after)
        if self.status==429:
            raise RateLimitError(retry_after=self.retry_after)
        if self.status==401:
            raise AuthExpiredError("Conversation hydration authentication failed")
        # A forbidden or missing conversation cannot safely be retried on
        # this request, and is not evidence that another conversation is OK.
        raise RuntimeError("Conversation hydration rejected by upstream")

    async def wait(self, awaitable):
        task=asyncio.create_task(awaitable)
        alarm=asyncio.create_task(self.failure.wait())
        try:
            await asyncio.wait((task,alarm),return_when=asyncio.FIRST_COMPLETED)
            self.check()
            return await task
        finally:
            for t in (task,alarm):
                if not t.done():t.cancel()
            await asyncio.gather(task,alarm,return_exceptions=True)


def observe(driver,msg,kind):
    watch=getattr(driver,"_navigation_watch",None)
    if isinstance(watch,NavigationWatch):
        (watch.request if kind=="request" else watch.response)(msg)
