import json
import unittest
from aiohttp import web
from aiohttp.test_utils import TestClient,TestServer
from chatgpt_web2api.kestrel import Runtime
from chatgpt_web2api.api_contract import validate_chat
from chatgpt_web2api.api_audit import request_shape

class ApiAuditTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_http_rejection_has_shape_and_param_without_values(self):
        rt=Runtime(lambda r:None if r.headers.get("Authorization")=="Bearer fixture-secret" else web.Response(status=401))
        app=web.Application(middlewares=[rt.middleware])
        async def handler(req):
            body=await req.json()
            error=validate_chat(body)
            return error if error is not None else web.json_response({"answer":"private-answer"})
        app.router.add_post("/v1/chat/completions",handler)
        app.router.add_get("/metrics",rt.metrics)
        headers={"Authorization":"Bearer fixture-secret"}
        body={"model":"GPT-6.2-instant","messages":[{"role":"user","content":"private-prompt"}],"temperature":.7,"metadata":{"secret":"private-metadata"},"conversation_id":"private-id"}
        with self.assertLogs("chatgpt_web2api.kestrel",level="INFO") as log:
            async with TestClient(TestServer(app)) as c:
                r=await c.post("/v1/chat/completions",json=body,headers=headers)
                self.assertEqual(r.status,400)
                self.assertEqual((await r.json())["error"]["param"],"temperature")
                row=(await (await c.get("/metrics",headers=headers)).json())["recent_requests"][-1]
                self.assertEqual(row["error_param"],"temperature")
                self.assertEqual(row["error_code"],"unsupported_parameter")
                self.assertEqual(row["request_id"],r.headers["X-Request-ID"])
                self.assertIn({"name":"temperature","type":"number"},row["request_shape"]["parameters"])
                self.assertEqual(row["request_shape"]["message_count"],1)
                self.assertEqual(row["cdp_calls"],0)
                bad=await c.post("/v1/chat/completions",json=body)
                self.assertEqual(bad.status,401)
                self.assertTrue(bad.headers.get("X-Request-ID"))
                self.assertEqual(row["submission_state"],"not_submitted")
                self.assertEqual(row["http_status"],400)
        whole=json.dumps(row)+" ".join(log.output)
        for secret in ("private-prompt","fixture-secret","private-metadata","private-id","private-answer"):
            self.assertNotIn(secret,whole)
        self.assertIn("API result",whole)
    def test_bounds_and_untrusted_names(self):
        body={"sk-secret-value":"hidden","bad\nname":1,"model":"private-model","messages":[{"role":"private-role","content":"private-text"}]*100}
        body.update({f"field{i}":i for i in range(100)})
        out=request_shape(body)
        self.assertEqual(len(out["parameters"]),48)
        self.assertEqual(len(out["messages"]),16)
        self.assertTrue(out["parameters_truncated"])
        self.assertTrue(out["messages_truncated"])
        self.assertEqual(out["parameters"][0]["name"],"[redacted]")
        self.assertEqual(out["parameters"][1]["name"],"[redacted]")
        self.assertNotIn("private-",json.dumps(out))
    async def test_success_and_legacy_endpoint_not_changed(self):
        rt=Runtime(lambda r:None)
        app=web.Application(middlewares=[rt.middleware])
        async def handler(req):
            data=await req.json()
            self.assertIsNone(validate_chat(data))
            self.assertIsNone(validate_chat(data))
            return web.json_response({"ok":True})
        app.router.add_post("/chat/completions",handler)
        with self.assertLogs("chatgpt_web2api.kestrel",level="INFO") as log:
            async with TestClient(TestServer(app)) as c:
                r=await c.post("/chat/completions",json={"messages":[{"role":"user","content":"fixture"}],"stream":False})
                self.assertEqual(r.status,200)
        self.assertEqual(sum("API request id=" in x for x in log.output),1)
        self.assertEqual(rt.samples[-1]["api_route"],"/chat/completions")
        self.assertTrue(any("API result" in line and "status=200" in line for line in log.output))
        self.assertEqual(rt.samples[-1]["http_status"],200)
    async def test_model_lookup_logs_template_not_path_value(self):
        rt=Runtime(lambda r:None)
        app=web.Application(middlewares=[rt.middleware])
        async def handler(req):return web.json_response({"error":{"code":"model_not_found"}},status=404)
        app.router.add_get("/v1/models/{model}",handler)
        with self.assertLogs("chatgpt_web2api.kestrel",level="INFO") as log:
            async with TestClient(TestServer(app)) as c:
                r=await c.get("/v1/models/private-id?key=private-key")
                self.assertEqual(r.status,404)
        whole=" ".join(log.output)
        self.assertIn("/v1/models/{model}",whole)
        self.assertNotIn("private-",whole)

    async def test_http_exception_correlated(self):
        rt=Runtime(lambda r:None)
        app=web.Application(middlewares=[rt.middleware])
        async def handler(req):raise web.HTTPRequestEntityTooLarge(max_size=10,actual_size=20)
        app.router.add_post("/v1/chat/completions",handler)
        async with TestClient(TestServer(app)) as c:
            r=await c.post("/v1/chat/completions")
            self.assertEqual(r.status,413)
            self.assertEqual(r.headers["X-Request-ID"],rt.samples[-1]["request_id"])
            self.assertEqual(rt.samples[-1]["http_status"],413)

    def test_shape_aggregate_and_flags(self):
        row=request_shape({"messages":[{"role":"tool","content":"private-result"}]*136,
                           "tools":[{"type":"function","function":{"name":"private-tool"}}],
                           "stream_options":{"include_usage":True}})
        self.assertEqual(row["role_counts"],{"tool":136})
        self.assertEqual(row["tool_count"],1)
        self.assertEqual(row["function_tool_count"],1)
        self.assertTrue(row["include_usage"])
        self.assertNotIn("private-",json.dumps(row))
