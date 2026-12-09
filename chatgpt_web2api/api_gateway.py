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

    def error(self,status,code,message,rid,submitted=False,stage="gateway",**details):
        resp=make_error(status,code,message,submitted=submitted,stage=stage,request_id=rid,**details)
        resp.headers["X-Request-ID"]=rid
        return resp

    async def start(self,host="0.0.0.0",port=8080):
        self.session=ClientSession(timeout=ClientTimeout(total=None,connect=2,sock_connect=2,
                         sock_read=max(240,self.config.server.request_timeout+120)),auto_decompress=False)
        app=web.Application(client_max_size=10*1024*1024)
        app.router.add_route("*","/{path:.*}",self.handle)
        self.runner=web.AppRunner(app,handler_cancellation=False)
        await self.runner.setup()
        await web.TCPSite(self.runner,host,port).start()

    async def close(self):
        if self.runner: await self.runner.cleanup()
        if self.session: await self.session.close()

    async def browser_status(self):
        """Read all candidate tabs concurrently, without mutating any page."""
        from .server_login import cdp_command
        from .rest_owned_pool import AccountGuard
        try:
            async with asyncio.timeout(3):
                async with self.session.get("http://127.0.0.1:%d/json/list"%self.config.chrome.cdp_port) as resp:
                    pages=await resp.json(content_type=None)
            if not isinstance(pages,list):
                raise ValueError("Invalid CDP target list")
        except Exception:
            return "browser_disconnected","Browser or CDP connection is unavailable.",False

        candidates=[p for p in pages if isinstance(p,dict) and p.get("type")=="page"
                    and isinstance(p.get("url"),str) and p["url"].startswith("https://chatgpt.com/")]
        if not candidates:
            return "page_not_ready","No ChatGPT page is open.",True

        async def probe(page):
            try:
                async with asyncio.timeout(3):
                    result=await cdp_command(page["webSocketDebuggerUrl"],"Runtime.evaluate",{
                        "expression":AccountGuard.readiness_expression(),"returnByValue":True})
                    flags=result.get("result",{}).get("value",{})
                if not isinstance(flags,dict) or flags.get("origin") is not True:
                    return "unknown"
                if flags.get("challenge") is True:return "challenge"
                if flags.get("login") is True:return "login"
                if flags.get("signed_in") is True and flags.get("composer") is True:return "ready"
                return "loading"
            except Exception:
                return "unknown"

        # The owned pool has at most eight active workers. Also inspect
        # other ChatGPT tabs, with a bound on read-only CDP connections.
        states=await asyncio.gather(*(probe(p) for p in candidates[:32]))
        if len(candidates)>32:states.append("unknown")
        logger.info("GATEWAY_BROWSER_READINESS candidates=%s checked=%s ready=%s loading=%s login=%s challenge=%s unknown=%s",
                    len(candidates),min(32,len(candidates)),*(states.count(k) for k in ("ready","loading","login","challenge","unknown")))
        if "ready" in states:
            return "api_backend_unavailable","A ChatGPT composer is ready; the API backend is starting or recovering.",True
        if "unknown" in states:
            return "browser_readiness_unverified","No ready composer was verified; some browser pages could not be inspected.",True
        if all(x=="challenge" for x in states):
            return "cloudflare_challenge","Cloudflare verification is required; complete it manually in the browser.",True
        if all(x=="login" for x in states):
            return "auth_required","ChatGPT session requires manual sign-in.",True
        if "loading" not in states:
            return "browser_readiness_unverified","Browser pages show mixed authentication or verification states.",True
        return "page_not_ready","No inspected ChatGPT composer is ready.",True

    async def backend_readiness(self,request):
        """One read-only local readiness probe, never replay the failed POST."""
        try:
            async with asyncio.timeout(2):
                async with self.session.get("http://127.0.0.1:%d/ready"%self.backend_port,
                        headers={"Authorization":request.headers.get("Authorization","")},
                        allow_redirects=False) as resp:
                    status=resp.status
                    raw=await resp.content.read(16385)
                    if len(raw)<=16384 and status in (200,503):
                        try:obj=json.loads(raw)
                        except (ValueError,TypeError):obj=None
                        if isinstance(obj,dict):
                            if obj.get("accepting_requests") is True:return "accepting"
                            if obj.get("accepting_requests") is False:return "not_ready"
                    return "reachable"
        except (ClientError,OSError,TimeoutError):
            return "unreachable"
        except Exception:
            return "unverified"

    async def unavailable(self,request,rid):
        runtime=os.getenv("RUNTIME_DIRECTORY")
        if runtime and (Path(runtime)/"engine-paused").exists():
            code,msg,chrome="engine_paused","Engine paused for manual browser use.",False
            backend="paused"
        else:
            (code,msg,chrome),backend=await asyncio.gather(
                self.browser_status(),self.backend_readiness(request))
            if backend=="accepting":
                # Backend recovered after the original connection refusal.
                # Do not claim a browser failure or replay the request.
                code,msg="api_backend_unavailable","API backend became available after the connection failed; the original request was not forwarded."
            elif backend in ("reachable","not_ready") and code in ("browser_disconnected","browser_readiness_unverified"):
                code,msg="api_backend_unavailable","API backend is reachable but its browser readiness is not verified."
        logger.warning("GATEWAY_UNAVAILABLE request_id=%s code=%s backend_readiness=%s browser_present=%s",
                       rid,code,backend,chrome)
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
        return self.error(401 if code=="auth_required" else 503,code,msg+" No message was submitted.",rid,
                          backend_readiness=backend,browser_present=chrome)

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

    def remember_failed(self,key,rid,code,submitted=None,conversation_id=None,*,response_completed=False):
        # Store only bounded provenance, not request/response contents.
        import re
        code=code if isinstance(code,str) and re.fullmatch(r"[a-z0-9_]{1,80}",code) else "unknown"
        rid=rid if isinstance(rid,str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}",rid) else None
        cid=conversation_id if isinstance(conversation_id,str) and re.fullmatch(r"[0-9a-fA-F-]{36}",conversation_id) else None
        from .completed_turn_recovery import duplicate_cooldown
        cooldown=duplicate_cooldown(code=code,submitted=submitted,completed=response_completed,cid=cid)
        self.failed[key]={"expires":time.monotonic()+cooldown,"request_id":rid,"code":code,
                          "submitted":submitted if type(submitted) is bool else None,"conversation_id":cid,
                          "response_completed":response_completed is True}
        while len(self.failed)>2048:
            del self.failed[next(iter(self.failed))]

    async def handle(self,request):
        rid=uuid.uuid4().hex
        if not self.authorized(request):
            return web.json_response({"error":{"code":"invalid_api_key","type":"invalid_request_error","message":"Invalid API key","param":None}},status=401,headers={"X-Request-ID":rid})
        body=await request.read()
        key=self.fingerprint(request,body)
        now=time.monotonic()
        self.failed={k:v for k,v in self.failed.items() if v["expires"]>now}
        if key and key in self.failed:
            prior=self.failed[key]
            details={"original_error_code":prior["code"],"original_request_id":prior["request_id"],
                     "original_message_submitted":prior["submitted"],
                     "remaining_seconds":max(1,int(prior["expires"]-now)+1)}
            if prior["conversation_id"]:details["conversation_id"]=prior["conversation_id"]
            if prior.get("response_completed"):details["response_completed"]=True
            logger.warning("GATEWAY_DUPLICATE request_id=%s original_request_id=%s original_error=%s submitted=%s",
                           rid,prior["request_id"],prior["code"],prior["submitted"])
            return self.error(422,"duplicate_failed_request",
                "A previous identical request failed after submission or with uncertain submission. No new message was sent; inspect the original error before recovery.",
                rid,False,**details)
        if key and key in self.pending:
            return self.error(422,"duplicate_in_progress",
                "Identical request is still in progress. No second message was sent.",rid,False)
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
                            error=json.loads(data).get("error",{})
                            if error.get("message_submitted",None) is not False:
                                self.remember_failed(key,upstream_id,error.get("code"),error.get("message_submitted"),error.get("conversation_id"),
                                    response_completed=error.get("response_completed") is True and error.get("recovery_eligible") is True)
                        except (ValueError,TypeError,AttributeError): pass
                    return web.Response(body=data,status=upstream.status,headers=out)
                # Explicitly prevent intermediary response buffering and
                # transformations even if an upstream header is missing.
                out["Cache-Control"]="no-cache, no-transform"
                out["X-Accel-Buffering"]="no"
                stream=web.StreamResponse(status=upstream.status,headers=out)
                downstream_lost=False
                try:
                    await stream.prepare(request)
                except ConnectionError:
                    downstream_lost=True
                content_frames=0
                first_content_ns=last_content_ns=None
                max_write_ms=0.0
                # Forward complete frames; never append an error inside a truncated SSE event.
                buf=bytearray()
                async for data in upstream.content.iter_any():
                    buf.extend(data)
                    while (i:=buf.find(b"\n\n"))>=0:
                        frame=bytes(buf[:i+2])
                        del buf[:i+2]
                        is_content=False
                        if frame.strip()==b"data: [DONE]" or frame.startswith(b"event: response.completed\n"):
                            terminal=True
                        elif frame.startswith(b"event: error\n") or frame.startswith(b"data: {"):
                            try:
                                value=json.loads(next(line[6:] for line in frame.splitlines() if line.startswith(b"data: ")))
                                error=value.get("error") if isinstance(value,dict) else None
                                if isinstance(value,dict):
                                    choices=value.get("choices")
                                    if isinstance(choices,list):
                                        is_content=any(isinstance(c,dict) and isinstance(c.get("delta"),dict)
                                            and isinstance(c["delta"].get("content"),str) and bool(c["delta"]["content"])
                                            for c in choices)
                                if frame.startswith(b"event: error\n"): error=value
                                if isinstance(error,dict):
                                    terminal=True
                                    if key and error.get("message_submitted",None) is not False:
                                        self.remember_failed(key,upstream_id,error.get("code"),error.get("message_submitted"),error.get("conversation_id"),
                                    response_completed=error.get("response_completed") is True and error.get("recovery_eligible") is True)
                            except (ValueError,TypeError,StopIteration): pass
                        start_ns=time.time_ns()
                        if not downstream_lost:
                            try:
                                await stream.write(frame)
                            except ConnectionError:
                                downstream_lost=True
                                logger.info("GATEWAY_DOWNSTREAM_LOST request_id=%s",upstream_id)
                        if is_content and not downstream_lost:
                            content_frames+=1
                            if first_content_ns is None:first_content_ns=start_ns
                            last_content_ns=start_ns
                            max_write_ms=max(max_write_ms,(time.time_ns()-start_ns)/1e6)
                            logger.info("GATEWAY_SSE_CONTENT request_id=%s frame=%s write_ns=%s",
                                        upstream_id,content_frames,start_ns)
                            # Give downstream socket transport a scheduling
                            # opportunity after each genuine public delta.
                            await asyncio.sleep(0)
                    if len(buf)>32*1024*1024:
                        raise ValueError("SSE frame size limit")
                if not terminal:
                    raise ConnectionError("SSE ended without terminal event")
                if not downstream_lost:
                    try:
                        await stream.write_eof()
                    except ConnectionError:
                        downstream_lost=True
                if downstream_lost:
                    if key and key not in self.failed:
                        self.remember_failed(key,upstream_id,"client_disconnected",None)
                    return stream
                logger.info("GATEWAY_SSE_COMPLETE request_id=%s content_frames=%s content_span_ms=%s max_write_ms=%.3f",
                            upstream_id,content_frames,
                            round((last_content_ns-first_content_ns)/1e6,3) if first_content_ns is not None else None,
                            max_write_ms)
                return stream
        except ClientConnectorError:
            # No backend TCP connection was established: never submitted.
            if not dispatched:
                return await self.unavailable(request,rid)
            raise
        except asyncio.CancelledError:
            if key and not terminal: self.remember_failed(key,upstream_id,"cancelled",None)
            raise
        except Exception as exc:
            code=("api_backend_timeout" if isinstance(exc,TimeoutError) else
                  "browser_disconnected" if isinstance(exc,(ClientError,ConnectionError,OSError)) else "api_gateway_error")
            if key and not terminal:self.remember_failed(key,upstream_id,code,None)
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
