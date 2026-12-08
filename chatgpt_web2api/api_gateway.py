"""Local, always-on API front door for the persistent-browser container.

The browser supervisor may restart its private backend without closing the
public listener. POST requests are forwarded at most once. No challenge
solving, navigation, or browser mutation is performed by this module.
"""
import asyncio
import hashlib
import hmac
import json
import logging
import os
import time
import uuid
from pathlib import Path
from aiohttp import web, ClientSession, ClientTimeout, ClientConnectorError, ClientError
from .api_errors import make_error

logger=logging.getLogger(__name__)
HOP={"connection","keep-alive","proxy-authenticate","proxy-authorization","te","trailer",
     "transfer-encoding","upgrade","host","content-length","expect"}
CHAT={"/v1/chat/completions","/chat/completions","/v1/responses"}

class Gateway:
    def __init__(self,config,backend_port=8081):
        self.config=config
        self.backend_port=backend_port
        self.session=None
        self.runner=None
        self.failed={}
        self.pending=set()

    def authorized(self,request):
        auth=request.headers.get("Authorization","")
        return auth.startswith("Bearer ") and any(
            hmac.compare_digest(auth[7:].encode(),key.encode()) for key in self.config.server.api_keys)

    def error(self,status,code,message,rid,submitted=False,stage="gateway"):
        resp=make_error(status,code,message,submitted=submitted,stage=stage,request_id=rid)
        resp.headers["X-Request-ID"]=rid
        return resp

    async def start(self,host="0.0.0.0",port=8080):
        self.session=ClientSession(timeout=ClientTimeout(total=None,connect=2,sock_connect=2,
                         sock_read=max(240,self.config.server.request_timeout+120)),auto_decompress=False)
        app=web.Application(client_max_size=10*1024*1024)
        app.router.add_route("*","/{path:.*}",self.handle)
        self.runner=web.AppRunner(app,handler_cancellation=True)
        await self.runner.setup()
        await web.TCPSite(self.runner,host,port).start()

    async def close(self):
        if self.runner: await self.runner.cleanup()
        if self.session: await self.session.close()

    async def browser_status(self):
        from .server_login import cdp_command
        from .rest_owned_pool import AccountGuard
        try:
            async with asyncio.timeout(3):
                async with self.session.get("http://127.0.0.1:%d/json/list"%self.config.chrome.cdp_port) as resp:
                    pages=await resp.json(content_type=None)
                for page in pages:
                    if page.get("type")!="page" or not page.get("url","").startswith("https://chatgpt.com/"):
                        continue
                    result=await cdp_command(page["webSocketDebuggerUrl"],"Runtime.evaluate",{
                        "expression":AccountGuard.readiness_expression(),"returnByValue":True})
                    flags=result.get("result",{}).get("value",{})
                    if flags.get("challenge") is True:
                        return "cloudflare_challenge","Cloudflare verification is required; complete it manually in the browser.",True
                    if flags.get("login") is True:
                        return "auth_required","ChatGPT session requires manual sign-in.",True
                    if flags.get("composer") is not True:
                        return "page_not_ready","ChatGPT page or composer is not ready.",True
                    return "api_backend_unavailable","Browser is present; API backend is starting or recovering.",True
                return "page_not_ready","No ChatGPT page is ready.",True
        except Exception:
            return "browser_disconnected","Browser or CDP connection is unavailable.",False

    async def unavailable(self,request,rid):
        runtime=os.getenv("RUNTIME_DIRECTORY")
        if runtime and (Path(runtime)/"engine-paused").exists():
            code,msg,chrome="engine_paused","Engine paused for manual browser use.",False
        else:
            code,msg,chrome=await self.browser_status()
        path=request.path
        if path=="/live":
            return web.json_response({"live":True},headers={"X-Request-ID":rid})
        if path in ("/health","/"):
            return web.json_response({"status":"degraded" if chrome else "broken","chrome_running":chrome,
                "cdp_connected":False,"driver_connected":False,"ready":False,"open_breakers":[],
                "last_error":code,"gateway_live":True},headers={"X-Request-ID":rid})
        if path=="/ready":
            return web.json_response({"ready":False,"accepting_requests":False,"ready_for_new_chat":False,
                "error":{"code":code,"message":msg}},status=503,headers={"X-Request-ID":rid,"x-should-retry":"false"})
        if path=="/v1/models" or path.startswith("/v1/models/"):
            from .model_modes import MODEL_IDS
            models=[{"id":m,"object":"model","created":1700000000,"owned_by":"chatgpt-web"} for m in MODEL_IDS]
            if path=="/v1/models":
                return web.json_response({"object":"list","data":models})
            for model in models:
                if model["id"].lower()==path.rsplit("/",1)[1].lower():
                    return web.json_response(model)
            return self.error(404,"model_not_found","Model not found.",rid)
        return self.error(401 if code=="auth_required" else 503,code,msg+" No message was submitted.",rid)

    def fingerprint(self,request,body):
        if request.method!="POST" or request.path not in CHAT:
            return None
        try:
            obj=json.loads(body)
            if isinstance(obj,dict):
                obj.pop("stream",None)
                obj.pop("stream_options",None)
                body=json.dumps(obj,sort_keys=True,separators=(",",":"),ensure_ascii=True).encode()
        except (ValueError,TypeError,RecursionError):
            pass
        route="/v1/chat/completions" if request.path=="/chat/completions" else request.path
        return hashlib.sha256(request.headers.get("Authorization","").encode()+b"\0"+route.encode()+b"\0"+body).digest()

    async def handle(self,request):
        rid=uuid.uuid4().hex
        if not self.authorized(request):
            return web.json_response({"error":{"code":"invalid_api_key","type":"invalid_request_error","message":"Invalid API key","param":None}},status=401,headers={"X-Request-ID":rid})
        body=await request.read()
        key=self.fingerprint(request,body)
        now=time.monotonic()
        self.failed={k:v for k,v in self.failed.items() if v>now}
        if key and (key in self.failed or key in self.pending):
            return self.error(422,"duplicate_failed_request" if key in self.failed else "duplicate_in_progress",
                "Identical request is in progress or its previous submission is uncertain; do not automatically resend.",rid,None)
        if key: self.pending.add(key)
        dispatched=False
        stream=None
        terminal=False
        upstream_id=rid
        try:
            headers={k:v for k,v in request.headers.items() if k.lower() not in HOP and k.lower()!="accept-encoding"}
            headers["Accept-Encoding"]="identity"
            async with self.session.request(request.method,"http://127.0.0.1:%d"%self.backend_port+request.rel_url.raw_path_qs,
                                            headers=headers,data=body or None,allow_redirects=False) as upstream:
                dispatched=True
                upstream_id=upstream.headers.get("X-Request-ID",rid)
                out={k:v for k,v in upstream.headers.items() if k.lower() not in HOP}
                if upstream.content_type!="text/event-stream":
                    data=await upstream.read()
                    if key and upstream.status>=400:
                        try:
                            if json.loads(data).get("error",{}).get("message_submitted",False) is not False:
                                self.failed[key]=time.monotonic()+300
                        except (ValueError,TypeError,AttributeError): pass
                    return web.Response(body=data,status=upstream.status,headers=out)
                stream=web.StreamResponse(status=upstream.status,headers=out)
                await stream.prepare(request)
                # Forward complete frames; never append an error inside a truncated SSE event.
                buf=bytearray()
                async for data in upstream.content.iter_any():
                    buf.extend(data)
                    while (i:=buf.find(b"\n\n"))>=0:
                        frame=bytes(buf[:i+2])
                        del buf[:i+2]
                        if frame.strip()==b"data: [DONE]" or frame.startswith(b"event: response.completed\n"):
                            terminal=True
                        elif frame.startswith(b"event: error\n") or frame.startswith(b"data: {"):
                            try:
                                value=json.loads(next(line[6:] for line in frame.splitlines() if line.startswith(b"data: ")))
                                error=value.get("error") if isinstance(value,dict) else None
                                if frame.startswith(b"event: error\n"): error=value
                                if isinstance(error,dict):
                                    terminal=True
                                    if key and error.get("message_submitted",None) is not False: self.failed[key]=time.monotonic()+300
                            except (ValueError,TypeError,StopIteration): pass
                        await stream.write(frame)
                    if len(buf)>32*1024*1024:
                        raise ValueError("SSE frame size limit")
                if not terminal:
                    raise ConnectionError("SSE ended without terminal event")
                await stream.write_eof()
                return stream
        except ClientConnectorError:
            # No backend TCP connection was established: never submitted.
            if not dispatched:
                return await self.unavailable(request,rid)
            raise
        except asyncio.CancelledError:
            if key and not terminal: self.failed[key]=time.monotonic()+300
            raise
        except Exception as exc:
            if key and not terminal: self.failed[key]=time.monotonic()+300
            code=("api_backend_timeout" if isinstance(exc,TimeoutError) else
                  "browser_disconnected" if isinstance(exc,(ClientError,ConnectionError,OSError)) else "api_gateway_error")
            status=504 if isinstance(exc,TimeoutError) else 503 if code=="browser_disconnected" else 500
            logger.warning("API gateway failure request_id=%s type=%s",upstream_id,type(exc).__name__)
            err=self.error(status,code,"API backend connection failed; submission may already have occurred. Do not automatically resend.",upstream_id,None)
            if stream is None: return err
            if not terminal:
                payload=json.loads(err.text)
                if request.path=="/v1/responses":
                    from .responses_adapter import stream_error
                    frame=stream_error(payload["error"])
                else:
                    frame=("data: "+json.dumps(payload)+"\n\n").encode()
                try: await stream.write(frame)
                except (ConnectionError,RuntimeError): return stream
            try: await stream.write_eof()
            except (ConnectionError,RuntimeError): pass
            return stream
        finally:
            if key: self.pending.discard(key)
