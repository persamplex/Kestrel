import asyncio,json,os,tempfile,unittest,uuid
from pathlib import Path
from unittest.mock import patch,AsyncMock
from chatgpt_web2api import json_bridge as bridge
from chatgpt_web2api.api_contract import validate_chat
from chatgpt_web2api.cdp_driver import StreamChunk,SendReadinessError
from chatgpt_web2api.rest_owned_pool import OwnedDriverBrowser
import test_rest_owned_pool as fixture

BODY={"model":"GPT-6.2-instant","messages":[{"role":"system","content":"fixture system"},{"role":"user","content":"fixture request"},{"role":"assistant","content":None,"tool_calls":[{"id":"call_old","type":"function","function":{"name":"lookup","arguments":"{}"}}]},{"role":"tool","tool_call_id":"call_old","content":"fixture result"}],"tools":[{"type":"function","function":{"name":"lookup","strict":True,"parameters":{"type":"object","properties":{"q":{"type":"string"}},"required":["q"],"additionalProperties":False}}}],"stream":True,"stream_options":{"include_usage":True},"max_completion_tokens":100,"reasoning_effort":"high"}
ANSWER=json.dumps({"content":"fixture answer","tool_calls":[]})
CALL=json.dumps({"content":None,"tool_calls":[{"id":"model-id","type":"function","function":{"name":"lookup","arguments":json.dumps({"q":"fixture"})}}]})
class ProtocolTests(unittest.TestCase):
    def test_exact_shape_with_136_messages(self):
        body={**BODY,"messages":BODY["messages"]*34}
        with patch.dict(os.environ,{"KESTREL_JSON_BRIDGE":"1"}):
            self.assertIsNone(validate_chat(body))
        wire=json.loads(bridge.prompt(body,body["model"]))
        self.assertEqual(len(wire["request"]["messages"]),136)
        self.assertEqual(wire["request"]["messages"],body["messages"])
        self.assertEqual(wire["request"]["tools"],body["tools"])
        self.assertNotIn("max_completion_tokens",wire["request"])
        self.assertEqual(bridge.ignored(body),["max_completion_tokens","reasoning_effort","stream_options.include_usage"])
    def test_function_and_constraints(self):
        msg,finish=bridge.parse_reply(CALL,BODY)
        self.assertEqual(finish,"tool_calls")
        self.assertTrue(msg["tool_calls"][0]["id"].startswith("call_"))
        self.assertEqual(json.loads(msg["tool_calls"][0]["function"]["arguments"]),{"q":"fixture"})
        for text,body in ((CALL,{**BODY,"tool_choice":"none"}),(CALL.replace("lookup","other"),BODY),
                          (CALL.replace('q\\\"','other\\\"'),BODY),
                          (ANSWER,{**BODY,"tool_choice":"required"})):
            with self.assertRaises(bridge.BridgeError):bridge.parse_reply(text,body)
    def test_invalid_response(self):
        for text in ("not json","{}","[]","{\"content\":\"a\",\"content\":\"b\",\"tool_calls\":[]}","{\"content\":null,\"tool_calls\":[]}"):
            with self.assertRaises(bridge.BridgeError):bridge.parse_reply(text,BODY)
    def test_json_response_formats(self):
        body={**BODY,"response_format":{"type":"json_object"}}
        with self.assertRaises(bridge.BridgeError):bridge.parse_reply(ANSWER,body)
        self.assertEqual(bridge.parse_reply(json.dumps({"content":json.dumps({"a":1}),"tool_calls":[]}),body)[1],"stop")
        body["response_format"]={"type":"json_schema","json_schema":{"name":"out","schema":{"type":"object","required":["a"],"properties":{"a":{"type":"integer"}}}}}
        self.assertIsNone(bridge.validate(body))
        with self.assertRaises(bridge.BridgeError):bridge.parse_reply(json.dumps({"content":"{}","tool_calls":[]}),body)
        body["response_format"]["json_schema"]["schema"]={"$ref":"https://example.invalid/schema"}
        self.assertEqual(bridge.validate(body).status,400)
    def test_unsupported_images_and_nonfunction_tools(self):
        for extra in ({"tools":[{"type":"web_search"}]},{"n":2},{"messages":[{"role":"user","content":[{"type":"image_url","image_url":{}}]}]}):
            self.assertEqual(bridge.validate({**BODY,**extra}).status,400)
    def test_private_one_shot(self):
        with tempfile.TemporaryDirectory() as tmp,patch.object(bridge,"CAPTURE",Path(tmp)):
            p=Path(tmp);p.chmod(0o700)
            marker=p/"capture-next";marker.touch(mode=0o600)
            x="a"*32;bridge.capture_once(BODY,x)
            self.assertFalse(marker.exists())
            out=p/("request-"+x+".json");self.assertEqual(out.stat().st_mode&0o777,0o600)
            self.assertEqual(json.loads(out.read_text()),BODY)
            bridge.capture_once(BODY,"b"*32)
            self.assertEqual(len(list(p.glob("request-*.json"))),1)

    def test_capture_expiry_and_limit(self):
        import time
        with tempfile.TemporaryDirectory() as tmp,patch.object(bridge,"CAPTURE",Path(tmp)):
            p=Path(tmp);p.chmod(0o700)
            marker=p/"capture-next";marker.touch(mode=0o600)
            os.utime(marker,(time.time()-301,time.time()-301))
            bridge.capture_once(BODY,"a"*32)
            self.assertFalse(marker.exists());self.assertEqual(list(p.glob("request-*.json")),[])
            for i in range(5):(p/f"request-{i}.json").write_text("{}")
            marker.touch(mode=0o600)
            bridge.capture_once(BODY,"b"*32)
            self.assertEqual(len(list(p.glob("request-*.json"))),5)
            self.assertFalse(marker.exists())

# Reuse the actual aiohttp owned-pool test harness without inheriting its
# legacy assertions as bridge tests.
class BridgeHTTPTests(fixture.OwnedPoolTests):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        env=patch.dict(os.environ,{"KESTREL_JSON_BRIDGE":"1"})
        env.start();self.addCleanup(env.stop)
        self.responses=[];self.sent=[]
        original=fixture.FixtureDriver._js_strict
        async def js(d,script,**kw):
            if script=="performance.timeOrigin":return 123.0
            if script==OwnedDriverBrowser.recycle_safe_expression():return True
            return await original(d,script,**kw)
        async def send(d,text,**kw):
            await d._guard(d)
            if d._foreground_lease is not None:
                await d._foreground_lease.verify();d._foreground_lease.release()
            if d._current_conv_id is None:d._current_conv_id=str(uuid.uuid4())
            self.sent.append((d.target_id,d._current_conv_id,json.loads(text)))
            v=self.responses.pop(0)
            if isinstance(v,Exception):raise v
            yield StreamChunk(delta=v[:len(v)//2])
            yield StreamChunk(delta=v[len(v)//2:])
            yield StreamChunk(delta="",finish_reason="stop")
        for name,fn in (("_js_strict",js),("send_and_stream",send)):
            p=patch.object(fixture.FixtureDriver,name,fn);p.start();self.addCleanup(p.stop)
        # Fixture websocket marker, not a real socket.
        p=patch.object(fixture.FixtureDriver,"_ws",object(),create=True);p.start();self.addCleanup(p.stop)
    async def bridge_post(self,body):
        return await self.client.post("/v1/chat/completions",json=body,headers={"Authorization":"Bearer fixture-key"})
    async def test_bridge_nonstream(self):
        self.responses=[ANSWER]
        r=await self.bridge_post({**BODY,"stream":False})
        self.assertEqual(r.status,200);d=await r.json()
        self.assertEqual(d["choices"][0]["message"]["content"],"fixture answer")
        self.assertNotIn("usage",d)
        self.assertIn("max_completion_tokens",r.headers["X-Kestrel-Ignored-Parameters"])
        self.assertEqual(self.sent[0][2]["request"]["messages"],BODY["messages"])
    async def test_bridge_stream_tool_calls(self):
        self.responses=[CALL]
        r=await self.bridge_post(BODY)
        self.assertEqual(r.status,200)
        raw=await r.text()
        rows=[json.loads(line[6:]) for line in raw.splitlines() if line.startswith("data: {")]
        self.assertEqual(rows[-1]["choices"][0]["finish_reason"],"tool_calls")
        calls=[x["choices"][0]["delta"]["tool_calls"] for x in rows if "tool_calls" in x["choices"][0]["delta"]]
        self.assertEqual(calls[0][0]["function"]["name"],"lookup")
        self.assertIn("data: [DONE]",raw);self.assertNotIn("model-id",raw)
    async def test_bridge_single_repair_same_chat(self):
        self.responses=["bad JSON",ANSWER]
        r=await self.bridge_post({**BODY,"stream":False})
        self.assertEqual(r.status,200)
        self.assertEqual(len(self.sent),2)
        self.assertEqual(self.sent[0][:2],self.sent[1][:2])
        self.assertEqual(self.sent[1][2],bridge.REPAIR)
        row=self.api._kestrel.samples[-1]
        self.assertEqual([x["kind"] for x in row["bridge_attempts"]],["initial","repair"])
        self.assertEqual([x["outcome"] for x in row["bridge_attempts"]],["complete","complete"])
        self.assertEqual(row["bridge_initial_failure_reason"],"invalid_json")
        self.assertEqual(row["bridge_finish_reason"],"stop")
        self.assertTrue(row["bridge_repair_succeeded"])
    async def test_bridge_failed_repair_stops(self):
        self.responses=["bad JSON","still bad"]
        r=await self.bridge_post({**BODY,"stream":False})
        self.assertEqual(r.status,502);self.assertEqual(len(self.sent),2)
        self.assertEqual((await r.json())["error"]["code"],"invalid_model_json")
    async def test_bridge_uncertain_send_never_replayed(self):
        self.responses=[SendReadinessError("uncertain")]
        r=await self.bridge_post({**BODY,"stream":False})
        self.assertGreaterEqual(r.status,400);self.assertEqual(len(self.sent),1)
    async def test_bridge_stream_error_no_done(self):
        self.responses=["bad JSON","still bad"]
        r=await self.bridge_post(BODY);raw=await r.text()
        self.assertIn("invalid_model_json",raw);self.assertNotIn("[DONE]",raw)
        async with asyncio.timeout(2):
            while not self.api._kestrel.samples:await asyncio.sleep(.005)
        row=self.api._kestrel.samples[-1]
        self.assertEqual(row["status"],"stream_error")
        self.assertEqual(row["http_status"],200)
        self.assertEqual(row["bridge_failure_reason"],"invalid_json")
    async def test_bridge_route_mismatch_refuses_repair(self):
        self.responses=["bad JSON",ANSWER]
        with patch.object(fixture.FixtureDriver,"_is_url_at_conversation",return_value=False):
            r=await self.bridge_post({**BODY,"stream":False})
        self.assertEqual(r.status,502);self.assertEqual(len(self.sent),1)
# Do not run parent fixture test methods under changed protocol mode.
for name in dir(fixture.OwnedPoolTests):
    if name.startswith("test_"):setattr(BridgeHTTPTests,name,None)
