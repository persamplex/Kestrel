import asyncio
import json
import socket
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
from aiohttp import web, ClientSession
from aiohttp.test_utils import TestServer,TestClient
from chatgpt_web2api.api_errors import error_response
from chatgpt_web2api.api_gateway import Gateway
from chatgpt_web2api.api_server import APIServer
from chatgpt_web2api.config import Config
from chatgpt_web2api.kestrel import active_trace,mark
from chatgpt_web2api.cdp_driver import (CloudflareChallengeError,AuthExpiredError,
    CDPReconnectError,SendReadinessError,CDPJSError)
from chatgpt_web2api.model_modes import ModelPickerUnavailable,ModeUnavailable
from chatgpt_web2api.network_reply import NetworkReplyError
from chatgpt_web2api.stage_deadline import StageDeadline

ERRORS=[
    (CloudflareChallengeError(),503,"cloudflare_challenge"),
    (AuthExpiredError(),401,"auth_required"),
    (ModeUnavailable("Visible editable composer is not ready"),503,"page_not_ready"),
    (ModelPickerUnavailable("fixture"),503,"model_picker_unavailable"),
    (NetworkReplyError("send_helper_unavailable_or_busy"),503,"send_helper_unavailable"),
    (NetworkReplyError("message_identity_unverified:send_helper_javascript_exception"),502,"send_message_failed"),
    (NetworkReplyError("message_identity_unverified:send_helper_submission_timeout"),504,"send_message_timeout"),
    (NetworkReplyError("message_identity_unverified:no_send_post"),502,"send_message_unverified"),
    (NetworkReplyError("stream_timeout"),504,"response_timeout"),
    (NetworkReplyError("upstream_payload_too_large"),413,"upstream_payload_too_large"),
    (CDPReconnectError("secret ignored"),503,"browser_disconnected"),
    (ConnectionResetError(),503,"browser_disconnected"),
    (CDPJSError("secret ignored"),502,"browser_javascript_error"),
    (StageDeadline("navigation"),504,"stage_timeout")
]
AUTH={"Authorization":"Bearer fixture-key"}
BODY={"model":"GPT-6.2-instant","messages":[{"role":"user","content":"fixture"}]}

class ErrorMap(unittest.TestCase):
    def test_every_code_and_submission_state(self):
        for state,marks in ((False,{}),(None,{"send_attempt":1}),(True,{"send_attempt":1,"submitted":2})):
            token=active_trace.set({"id":"fixture","marks":marks})
            try:
                for exc,status,code in ERRORS:
                    with self.subTest(state=state,code=code):
                        r=error_response(exc)
                        obj=json.loads(r.text)["error"]
                        self.assertEqual((r.status,obj["code"]),(status,code))
                        self.assertIs(obj["message_submitted"],state)
                        self.assertEqual(obj["request_id"],"fixture")
                        self.assertFalse(obj["retryable"])
                        self.assertEqual(r.headers["x-should-retry"],"false")
                        self.assertNotIn("secret ignored",r.text)
            finally:active_trace.reset(token)

class StreamErrors(unittest.IsolatedAsyncioTestCase):
    async def test_native_stream_and_nonstream_same_errors(self):
        config=Config();config.server.api_keys=["fixture-key"];config.server.require_api_key=True
        d=MagicMock()
        d._js_strict=AsyncMock(return_value='{"text":""}')
        api=APIServer(config,d,internal_worker=True)
        for exc,status,code in ERRORS:
            async def fail(*args,**kw):
                mark("send_attempt")
                raise exc
                yield
            d.send_and_stream=fail
            async def route(req):
                if (await req.json()).get("stream"):
                    return await api._stream_response(req,"GPT-6.2-instant","fixture",2)
                try:return await api._full_response(req,"GPT-6.2-instant","fixture",2)
                except Exception as e:return api._error_response(e)
            app=web.Application(middlewares=[api._kestrel.middleware])
            app.router.add_post("/v1/chat/completions",route)
            async with TestClient(TestServer(app)) as client:
                a=await client.post("/v1/chat/completions",json={**BODY,"stream":False},headers=AUTH)
                self.assertEqual(a.status,status)
                self.assertEqual((await a.json())["error"]["code"],code)
                b=await client.post("/v1/chat/completions",json={**BODY,"stream":True},headers=AUTH)
                self.assertEqual(b.status,200)
                raw=await b.text()
                self.assertIn(code,raw)
                self.assertNotIn("[DONE]",raw)
                self.assertIn('"message_submitted": null',raw)

class GatewayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.config=Config();self.config.server.api_keys=["fixture-key"]
        self.calls=0
        async def route(req):
            self.calls+=1
            body=await req.json()
            if body.get("stream"):
                out=web.StreamResponse(headers={"Content-Type":"text/event-stream","X-Request-ID":"upstream-fixture"})
                await out.prepare(req)
                if body.get("broken"):
                    await out.write(b'data: {"choices":[]}\n\ndata: {"truncated":')
                    req.transport.abort()
                    return out
                if body.get("error"):
                    await out.write(b'data: {"error":{"code":"model_picker_unavailable","message_submitted":false}}\n\n')
                else:
                    await out.write(b'data: {"choices":[]}\n\ndata: [DONE]\n\n')
                await out.write_eof()
                return out
            return web.json_response({"ok":True})
        app=web.Application();app.router.add_post("/v1/chat/completions",route)
        self.backend=TestServer(app);await self.backend.start_server()
        self.gateway=Gateway(self.config,self.backend.port)
        self.gateway.browser_status=AsyncMock(return_value=("browser_disconnected","Browser unavailable.",False))
        await self.gateway.start("127.0.0.1",0)
        self.url="http://127.0.0.1:%s"%self.gateway.runner.addresses[0][1]
        self.client=ClientSession()
        self.addAsyncCleanup(self.client.close)
        self.addAsyncCleanup(self.gateway.close)
        self.addAsyncCleanup(self.backend.close)

    async def post(self,body):
        return await self.client.post(self.url+"/v1/chat/completions",json=body,headers=AUTH)

    async def test_backend_offline_and_catalog(self):
        await self.backend.close()
        for code,status in (("browser_disconnected",503),("cloudflare_challenge",503),("auth_required",401),("page_not_ready",503)):
            self.gateway.browser_status.return_value=(code,"fixture",code!="browser_disconnected")
            for stream in (False,True):
                r=await self.post({**BODY,"stream":stream})
                self.assertEqual(r.status,status)
                self.assertEqual((await r.json())["error"]["code"],code)
        for path,status in (("/live",200),("/health",200),("/ready",503),("/v1/models",200)):
            async with self.client.get(self.url+path,headers=AUTH) as r:
                self.assertEqual(r.status,status)
                await r.read()
        self.assertEqual(self.calls,0)

    async def test_stream_disconnect_and_cross_mode_duplicate(self):
        r=await self.post({**BODY,"stream":True,"broken":True})
        self.assertEqual(r.status,200)
        raw=await r.text()
        self.assertIn("browser_disconnected",raw)
        self.assertNotIn("truncated",raw)
        self.assertNotIn("[DONE]",raw)
        r=await self.post({**BODY,"stream":False,"broken":True})
        self.assertEqual(r.status,422)
        error=(await r.json())["error"]
        self.assertEqual(error["code"],"duplicate_failed_request")
        self.assertEqual(error["original_error_code"],"browser_disconnected")
        self.assertEqual(error["original_request_id"],"upstream-fixture")
        self.assertIsNone(error["original_message_submitted"])
        self.assertFalse(error["message_submitted"])
        self.assertGreater(error["remaining_seconds"],0)
        self.assertEqual(self.calls,1)

    async def test_stream_success_and_known_failure_unchanged(self):
        for body in ({**BODY,"stream":True},{**BODY,"stream":True,"error":True}):
            r=await self.post(body);self.assertEqual(r.status,200)
            raw=await r.text()
            self.assertIn("model_picker_unavailable" if body.get("error") else "[DONE]",raw)
        r=await self.post({**BODY,"stream":False})
        self.assertEqual(await r.json(),{"ok":True})
        self.assertEqual(self.calls,3)

class GatewayReadinessTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.config=Config()
        self.config.server.api_keys=["fixture-key"]
        self.pages=[]
        self.flags={}
        self.backend_state="not_ready"
        self.probes=[]
        async def targets(req):return web.json_response(self.pages)
        async def ready(req):
            self.assertEqual(req.headers.get("Authorization"),AUTH["Authorization"])
            return web.json_response({"ready":self.backend_state=="accepting",
                "accepting_requests":self.backend_state=="accepting"},status=200 if self.backend_state=="accepting" else 503)
        app=web.Application()
        app.router.add_get("/json/list",targets)
        app.router.add_get("/ready",ready)
        self.server=TestServer(app)
        await self.server.start_server()
        self.config.chrome.cdp_port=self.server.port
        self.gateway=Gateway(self.config,self.server.port)
        self.gateway.session=ClientSession()
        self.addAsyncCleanup(self.gateway.session.close)
        self.addAsyncCleanup(self.server.close)
        async def probe(ws,method,params):
            self.probes.append(ws)
            self.assertEqual(method,"Runtime.evaluate")
            value=self.flags[ws]
            if isinstance(value,Exception):raise value
            return {"result":{"value":value}}
        self.patcher=patch("chatgpt_web2api.server_login.cdp_command",side_effect=probe)
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

    def tabs(self,*states):
        self.pages=[{"type":"page","url":"https://chatgpt.com/","webSocketDebuggerUrl":str(i)}
            for i,_ in enumerate(states)]
        values={"ready":{"origin":True,"signed_in":True,"composer":True},
                "loading":{"origin":True,"composer":False},
                "login":{"origin":True,"login":True},
                "challenge":{"origin":True,"challenge":True},
                "unknown":RuntimeError("probe failed")}
        self.flags={str(i):values[k] for i,k in enumerate(states)}
        self.probes.clear()

    async def test_ready_tab_wins_over_first_loading_or_blocked(self):
        for states in (("loading","ready"),("login","ready"),("challenge","ready"),("unknown","ready")):
            self.tabs(*states)
            code,_,present=await self.gateway.browser_status()
            self.assertEqual(code,"api_backend_unavailable")
            self.assertTrue(present)
            self.assertEqual(set(self.probes),{"0","1"})

    async def test_no_ready_tab_requires_complete_observation(self):
        for states,expected in [(("loading","loading"),"page_not_ready"),
                (("login","login"),"auth_required"),(("challenge","challenge"),"cloudflare_challenge"),
                (("login","challenge"),"browser_readiness_unverified"),
                (("loading","unknown"),"browser_readiness_unverified"),((),"page_not_ready")]:
            self.tabs(*states)
            self.assertEqual((await self.gateway.browser_status())[0],expected)

    async def test_recovered_backend_not_mislabeled_browser_failure(self):
        self.tabs("loading")
        self.backend_state="accepting"
        from types import SimpleNamespace
        r=await self.gateway.unavailable(SimpleNamespace(headers=AUTH,path="/v1/chat/completions"),"fixture")
        error=json.loads(r.text)["error"]
        self.assertEqual(r.status,503)
        self.assertEqual(error["code"],"api_backend_unavailable")
        self.assertEqual(error["backend_readiness"],"accepting")
        self.assertFalse(error["message_submitted"])
        self.assertFalse(error["retryable"])
        self.backend_state="not_ready"
        r=await self.gateway.unavailable(SimpleNamespace(headers=AUTH,path="/v1/chat/completions"),"fixture")
        self.assertEqual(json.loads(r.text)["error"]["code"],"page_not_ready")

if __name__=="__main__":unittest.main()
