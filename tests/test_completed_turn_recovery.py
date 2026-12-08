"""Offline regression tests for caller-initiated same-chat repair."""
import asyncio
import json
import os
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from aiohttp import ClientSession, web
from chatgpt_web2api import json_bridge as bridge
from chatgpt_web2api.api_gateway import Gateway
from chatgpt_web2api.completed_turn_recovery import duplicate_cooldown, mark_recovery_eligible
from chatgpt_web2api.conversation_affinity import ConversationHistory
from chatgpt_web2api.cdp_driver import SendReadinessError
import test_json_bridge as fixture

CID = "12345678-1234-1234-1234-123456789abc"

class RecoveryUnitTests(unittest.TestCase):
    def test_cooldown_matrix(self):
        base=dict(code="invalid_model_json",submitted=True,completed=True,cid=CID)
        with patch.dict(os.environ, {"KESTREL_COMPLETED_TURN_RECOVERY":"1"}):
            self.assertEqual(duplicate_cooldown(**base),30)
            for change in ({"submitted":None},{"submitted":False},{"completed":False},
                           {"cid":None},{"cid":"-"*36},{"code":"browser_error"}):
                self.assertEqual(duplicate_cooldown(**(base|change)),300)
        with patch.dict(os.environ, {"KESTREL_COMPLETED_TURN_RECOVERY":"0"}):
            self.assertEqual(duplicate_cooldown(**base),300)

    def test_durable_cooldown_and_uncertain_reservation(self):
        now=[100.0]; wall=[10000.0]
        scope=("fixture","normal-chat"); msgs=fixture.BODY["messages"]
        with tempfile.TemporaryDirectory() as d:
            kwargs=dict(clock=lambda:now[0],wall_clock=lambda:wall[0],
                        state_file=Path(d)/"state.json")
            h=ConversationHistory(**kwargs)
            self.assertTrue(h.remember_failed_turn(scope,msgs,CID,"original"))
            self.assertEqual(h.completed_turn_recovery_delay(h.failed_turn(scope,msgs)),30)
            now[0]+=29; wall[0]+=29
            h=ConversationHistory(**kwargs)
            record=h.failed_turn(scope,msgs)
            self.assertEqual(h.completed_turn_recovery_delay(record),1)
            now[0]+=1; wall[0]+=1
            self.assertEqual(h.completed_turn_recovery_delay(record),0)
            self.assertIsNone(h.failed_turn(("other","normal-chat"),msgs))
            self.assertIsNone(h.failed_turn(scope,[*msgs,{"role":"user","content":"new"}]))
            match=(CID,len(msgs))
            self.assertTrue(h.reserve(scope,msgs,match,CID,"uncertain"))
            h=ConversationHistory(**kwargs)
            self.assertEqual(h.blocked(scope,msgs,match)[2],"uncertain")
            h.resolve_reservation(scope,msgs)
            self.assertTrue(h.remember_failed_turn(scope,msgs,str(uuid.uuid4()),"ambiguous"))
            self.assertIsNone(h.completed_turn_recovery_delay(h.failed_turn(scope,msgs)))

    def test_format_only_no_original_task_or_tool_results(self):
        p=bridge.completed_turn_recovery_prompt(fixture.BODY)
        self.assertEqual(p["bridge_event"],"client_retry_completed_invalid_turn")
        self.assertNotIn("messages",p)
        self.assertNotIn("original_user_task",p["task_anchor"])
        self.assertNotIn("fixture request",str(p))
        self.assertNotIn("fixture result",str(p))
        self.assertEqual(p["tool_constraints"]["definitions"],fixture.BODY["tools"])

    def test_annotation_preserves_sse_frames(self):
        for prefix in (b"",b"event: error\n"):
            err={"code":"invalid_model_json","message_submitted":True,"conversation_id":CID}
            value=err if prefix else {"error":err}
            before=b'data: {"choices":[{"delta":{"content":"visible"}}]}\n\n'
            r=web.StreamResponse()
            r["bridge_pending_sse"]=before+prefix+b"data: "+json.dumps(value).encode()+b"\n\n"
            mark_recovery_eligible(r)
            raw=r["bridge_pending_sse"]
            self.assertTrue(raw.startswith(before))
            self.assertIn(b'"recovery_eligible": true',raw)
            self.assertNotIn(b"[DONE]",raw)

class RecoveryHTTPTests(fixture.BridgeHTTPTests):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        env=patch.dict(os.environ,{"KESTREL_COMPLETED_TURN_RECOVERY":"1"})
        env.start(); self.addCleanup(env.stop)
        self.history=self.api._async_queue.history
        self.gateway=Gateway(self.api._config,self.client.server.port)
        await self.gateway.start("127.0.0.1",0)
        self.addAsyncCleanup(self.gateway.close)
        self.http=ClientSession()
        self.addAsyncCleanup(self.http.close)
        self.url="http://127.0.0.1:%s/v1/chat/completions"%self.gateway.runner.addresses[0][1]

    async def post_recovery(self,body):
        return await self.http.post(self.url,json=body,headers={"Authorization":"Bearer fixture-key"})

    def advance_cooldown(self):
        old=self.history.clock
        self.history.clock=lambda:old()+31
        for record in self.gateway.failed.values(): record["expires"]-=31

    async def test_recovery_nonstream_and_validated_tool(self):
        body={**fixture.BODY,"stream":False}
        self.responses=["bad JSON","still bad",fixture.CALL]
        r=await self.post_recovery(body)
        self.assertEqual(r.status,502)
        error=(await r.json())["error"]
        self.assertTrue(error["recovery_eligible"])
        original=r.headers["X-Request-ID"]
        r=await self.post_recovery(body)
        self.assertEqual(r.status,422)
        duplicate=(await r.json())["error"]
        self.assertEqual(duplicate["original_request_id"],original)
        self.assertLessEqual(duplicate["remaining_seconds"],31)
        self.assertEqual(len(self.sent),2)
        self.advance_cooldown()
        r=await self.post_recovery(body)
        self.assertEqual(r.status,200,await r.text())
        result=await r.json()
        self.assertEqual(result["conversation_id"],error["conversation_id"])
        self.assertEqual(result["choices"][0]["finish_reason"],"tool_calls")
        self.assertEqual(len(self.sent),3)
        self.assertEqual(self.sent[0][1],self.sent[2][1])
        self.assertEqual(self.sent[2][2]["bridge_event"],"client_retry_completed_invalid_turn")

    async def test_recovery_sse_live_then_done(self):
        self.responses=["bad JSON","still bad",fixture.ANSWER]
        r=await self.post_recovery(fixture.BODY)
        raw=await r.text()
        self.assertIn('"recovery_eligible": true',raw)
        self.assertNotIn("[DONE]",raw)
        self.advance_cooldown()
        r=await self.post_recovery(fixture.BODY)
        raw=await r.text()
        self.assertIn("[DONE]",raw)
        frames=[json.loads(line[6:]) for line in raw.splitlines()
                if line.startswith("data: {")]
        content="".join(c.get("delta",{}).get("content","") or ""
                        for f in frames for c in f.get("choices",[]))
        self.assertEqual(content,"fixture answer")
        self.assertEqual(len(self.sent),3)
        self.assertEqual(self.sent[0][1],self.sent[2][1])

    async def test_second_invalid_recovery_never_auto_sends(self):
        body={**fixture.BODY,"stream":False}
        self.responses=["bad JSON","still bad","third bad"]
        r=await self.post_recovery(body); await r.read()
        self.advance_cooldown()
        r=await self.post_recovery(body)
        self.assertEqual(r.status,502)
        self.assertTrue((await r.json())["error"]["recovery_eligible"])
        self.assertEqual(len(self.sent),3)
        r=await self.post_recovery(body)
        self.assertEqual(r.status,422)
        await r.read()
        self.assertEqual(len(self.sent),3)

    async def test_uncertain_send_keeps_long_gateway_guard(self):
        self.responses=[SendReadinessError("uncertain")]
        body={**fixture.BODY,"stream":False}
        r=await self.post_recovery(body); await r.read()
        self.assertGreaterEqual(r.status,400)
        r=await self.post_recovery(body)
        self.assertEqual(r.status,422)
        self.assertGreater((await r.json())["error"]["remaining_seconds"],290)
        self.assertEqual(len(self.sent),1)

    async def test_pending_duplicate_cannot_send_twice(self):
        self.responses=["bad JSON","still bad",fixture.ANSWER]
        body={**fixture.BODY,"stream":False}
        r=await self.post_recovery(body); await r.read()
        self.advance_cooldown()
        self.live_gate=asyncio.Event()
        self.live_gate_on_send=3
        first=asyncio.create_task(self.post_recovery(body))
        try:
            async with asyncio.timeout(4):
                while len(self.sent)<3: await asyncio.sleep(.005)
            r=await self.post_recovery(body)
            self.assertEqual(r.status,422)
            self.assertEqual((await r.json())["error"]["code"],"duplicate_in_progress")
            self.assertEqual(len(self.sent),3)
        finally:
            self.live_gate.set()
            r=await first; await r.read()

# Reuse fixture infrastructure, not its inherited test cases.
for name in dir(fixture.BridgeHTTPTests):
    if name.startswith("test_") and name not in RecoveryHTTPTests.__dict__:
        setattr(RecoveryHTTPTests,name,None)
