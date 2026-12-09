"""Offline regression fixtures for direct format warnings and durable routes."""
import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch,MagicMock

from chatgpt_web2api import json_bridge as bridge
from chatgpt_web2api.conversation_affinity import ConversationHistory
from chatgpt_web2api.cdp_driver import SendReadinessError
from chatgpt_web2api.kestrel import active_trace
from chatgpt_web2api.identity_listener import IdentityListener,hash_sent_text
import test_json_bridge as fixture

CID="12345678-1234-1234-1234-123456789abc"
OTHER="12345678-1234-1234-1234-123456789abd"
SCOPE=("Bearer fixture-key","normal-chat")
PAST=[{"role":"system","content":"old system"},{"role":"user","content":"fixture task"}]
REPLY={"role":"assistant","content":"fixture answer"}
NEXT={"role":"user","content":"continue"}

class DurableRouteTests(unittest.TestCase):
    def test_leading_context_refresh_after_reload(self):
        with tempfile.TemporaryDirectory() as td:
            state=Path(td)/"private"/"affinity.json"
            h=ConversationHistory(state_file=state)
            self.assertTrue(h.commit_turn(SCOPE,PAST,REPLY,CID,body=fixture.BODY))
            h=ConversationHistory(state_file=state)
            changed=[{"role":"developer","content":"new system"},PAST[-1],REPLY,NEXT]
            match=h.match(SCOPE,changed)
            self.assertEqual(match,(CID,3))
            self.assertTrue(h.context_refresh(SCOPE,changed,match))
            self.assertIsNone(h.catalog_reference(SCOPE,changed,match,fixture.BODY))
            self.assertIsNone(h.match(("other","normal-chat"),changed))
            self.assertIsNone(h.match(SCOPE,[changed[0],{"role":"user","content":"edited"},REPLY,NEXT]))
            self.assertTrue(h.reserve(SCOPE,changed,match,CID,"fixture_pending"))
            h=ConversationHistory(state_file=state)
            # Changing the leading instructions cannot evade the prior
            # reservation bound to the exact original prefix.
            original=[*PAST,REPLY,{"role":"user","content":"different"}]
            self.assertEqual(h.blocked(SCOPE,original,h.match(SCOPE,original))[2],"fixture_pending")
            h.resolve_reservation(SCOPE,changed)
            self.assertTrue(h.commit_turn(SCOPE,changed,REPLY,CID))
            h=ConversationHistory(state_file=state)
            self.assertIsNone(h.match(SCOPE,original))
            self.assertTrue(h.unresolved_continuation(SCOPE,original))
            self.assertEqual(h.match(SCOPE,[*changed,REPLY,NEXT]),(CID,5))
            raw=state.read_text()
            for private in ("old system","new system","fixture task","fixture-key","fixture answer"):
                self.assertNotIn(private,raw)

    def test_ambiguous_routes_never_guess(self):
        h=ConversationHistory()
        h.remember(SCOPE,PAST,REPLY,CID)
        changed=[{"role":"system","content":"different system"},PAST[-1]]
        h.remember(SCOPE,changed,REPLY,OTHER)
        unknown=[{"role":"system","content":"third system"},PAST[-1],REPLY,NEXT]
        self.assertIsNone(h.match(SCOPE,unknown))
        self.assertTrue(h.unresolved_continuation(SCOPE,unknown))
        self.assertEqual(h.match(SCOPE,[*PAST,REPLY,NEXT]),(CID,3))
        self.assertEqual(h.match(SCOPE,[*changed,REPLY,NEXT]),(OTHER,3))

    def test_atomic_commit_failure_restores_old_route_and_reservation(self):
        with tempfile.TemporaryDirectory() as td:
            state=Path(td)/"private"/"affinity.json"
            h=ConversationHistory(state_file=state)
            self.assertTrue(h.commit_turn(SCOPE,PAST,REPLY,CID))
            msgs=[*PAST,REPLY,NEXT]
            self.assertTrue(h.reserve(SCOPE,msgs,h.match(SCOPE,msgs),CID,"fixture"))
            old=state.read_bytes()
            with patch.object(h.store,"save",return_value=False):
                self.assertFalse(h.commit_turn(SCOPE,msgs,REPLY,CID))
            self.assertEqual(state.read_bytes(),old)
            self.assertEqual(h.match(SCOPE,msgs),(CID,3))
            self.assertIsNotNone(h.blocked(SCOPE,msgs,h.match(SCOPE,msgs)))

    def test_warning_number_and_default(self):
        with patch.dict(os.environ,{},clear=True):
            self.assertEqual(bridge.warning_retry_limit(),3)
        for i in range(1,4):
            w=bridge.format_warning(i)
            self.assertIn(f"{i}/3",w)
            self.assertFalse(w.startswith("{"))
            self.assertIn("JSON",w)
            self.assertLess(len(w),300)
        self.assertIn("FINAL WARNING",bridge.format_warning(3))

class WarningIdentityTests(unittest.IsolatedAsyncioTestCase):
    async def test_plain_warning_is_exact_even_outside_request_context(self):
        w=bridge.format_warning(1)
        for actual,ok in ((w,True),(w+" altered",False)):
            listener=IdentityListener(MagicMock())
            token=active_trace.set({"bridge_plain_warning":True})
            try:
                scope=listener.arm_capture_scope(expected_text_hash=hash_sent_text(w),
                    expected_text=w,conversation_id=None,target_id="tab")
            finally:active_trace.reset(token)
            self.assertTrue(scope.strict_plain_warning)
            uid="00000000-0000-0000-0000-000000000001"
            payload={"action":"next","messages":[{"id":uid,"author":{"role":"user"},"content":{"parts":[actual]}}]}
            listener._on_request_will_be_sent({"params":{"requestId":"wire","request":{
                "url":"https://chatgpt.com/backend-api/f/conversation","method":"POST","postData":json.dumps(payload)}}})
            listener._on_response_received({"params":{"requestId":"wire","response":{"status":200}}})
            await asyncio.sleep(0)
            self.assertEqual(await listener.wait_for_captured_uuid(timeout=.1),uid if ok else None)
            if not ok:self.assertEqual(scope.capture_reason,"input_guard_plain_warning_mismatch")
            scope.close()

class WarningHTTPTests(fixture.BridgeHTTPTests):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        env=patch.dict(os.environ,{"KESTREL_JSON_WARNING_RETRIES":"3","KESTREL_STRICT_CONTINUATION":"1"})
        env.start();self.addCleanup(env.stop)

    def assert_warnings(self,n):
        self.assertEqual(len(self.sent),n+1)
        self.assertEqual([x[2] for x in self.sent[1:]],[bridge.format_warning(i) for i in range(1,n+1)])
        self.assertEqual(len({x[1] for x in self.sent}),1)

    async def test_three_plain_warnings_then_validated_tool_call(self):
        self.responses=["wrong","still wrong","third wrong",fixture.CALL]
        r=await self.bridge_post({**fixture.BODY,"stream":False})
        self.assertEqual(r.status,200,await r.text())
        obj=await r.json()
        self.assertEqual(obj["choices"][0]["finish_reason"],"tool_calls")
        self.assertEqual(obj["conversation_url"],"https://chatgpt.com/c/"+obj["conversation_id"])
        self.assert_warnings(3)

    async def test_warning_stops_after_first_valid_reply(self):
        self.responses=["bad JSON",fixture.ANSWER]
        r=await self.bridge_post(fixture.BODY)
        raw=await r.text()
        self.assertIn("[DONE]",raw)
        self.assert_warnings(1)
        rows=[json.loads(line[6:]) for line in raw.splitlines() if line.startswith("data: {")]
        self.assertEqual(rows[-1]["conversation_url"],"https://chatgpt.com/c/"+rows[-1]["conversation_id"])

    async def test_exhaustion_no_fourth_warning(self):
        self.responses=["bad 0","bad 1","bad 2","bad 3"]
        r=await self.bridge_post({**fixture.BODY,"stream":False})
        self.assertEqual(r.status,502,await r.text())
        err=(await r.json())["error"]
        self.assertEqual(err["code"],"invalid_model_json")
        self.assertTrue(err["response_completed"])
        self.assert_warnings(3)

    async def test_uncertain_warning_stops_without_another_send(self):
        self.responses=["bad JSON",SendReadinessError("uncertain")]
        r=await self.bridge_post({**fixture.BODY,"stream":False})
        self.assertGreaterEqual(r.status,400)
        await r.read()
        self.assert_warnings(1)

    async def test_invalid_semantic_tool_stops_warning_chain(self):
        self.responses=["bad JSON",fixture.CALL.replace("lookup","undeclared")]
        r=await self.bridge_post({**fixture.BODY,"stream":False})
        self.assertEqual(r.status,502)
        await r.read()
        self.assert_warnings(1)

    async def test_leading_context_refresh_after_real_state_reload(self):
        queue=self.api._async_queue
        with tempfile.TemporaryDirectory() as td:
            state=Path(td)/"private"/"affinity.json"
            queue.history=ConversationHistory(state_file=state)
            self.responses=[fixture.CALL,fixture.ANSWER]
            body={**fixture.BODY,"messages":PAST,"stream":False}
            r=await self.bridge_post(body);self.assertEqual(r.status,200,await r.text())
            result=await r.json()
            assistant=result["choices"][0]["message"]
            tool={"role":"tool","tool_call_id":assistant["tool_calls"][0]["id"],"content":"fixture result"}
            queue.history=ConversationHistory(state_file=state)
            new_system={"role":"system","content":"refreshed caller context"}
            next_body={**body,"messages":[new_system,PAST[-1],assistant,tool]}
            r=await self.bridge_post(next_body);self.assertEqual(r.status,200,await r.text())
            obj=await r.json()
            self.assertEqual(obj["conversation_id"],result["conversation_id"])
            self.assertEqual(obj["conversation_url"],result["conversation_url"])
            self.assertEqual(self.sent[-1][2]["request"]["messages"],[new_system,tool])
            self.assertIn("replace the previous",self.sent[-1][2]["instruction"])
            self.assertEqual(self.sent[-1][2]["request"]["tools"],body["tools"])
            self.assertEqual(len(self.sent),2)

    async def test_wrong_explicit_id_is_not_allowed_to_override_history(self):
        self.responses=[fixture.ANSWER]
        r=await self.bridge_post({**fixture.BODY,"stream":False})
        result=await r.json()
        msgs=[*fixture.BODY["messages"],result["choices"][0]["message"],NEXT]
        r=await self.bridge_post({**fixture.BODY,"messages":msgs,"conversation_id":OTHER,"stream":False})
        self.assertEqual(r.status,409,await r.text())
        self.assertEqual((await r.json())["error"]["code"],"conversation_identity_conflict")
        self.assertEqual(len(self.sent),1)

    async def test_unmatched_old_call_id_fails_closed(self):
        self.responses=[]
        msgs=[*PAST,{"role":"assistant","content":None,"tool_calls":[{"id":"call_"+"a"*24,
              "type":"function","function":{"name":"lookup","arguments":"{}"}}]},
              {"role":"tool","tool_call_id":"call_"+"a"*24,"content":"done"}]
        r=await self.bridge_post({**fixture.BODY,"messages":msgs,"stream":False})
        self.assertEqual(r.status,409,await r.text())
        self.assertEqual((await r.json())["error"]["code"],"conversation_identity_required")
        self.assertFalse(self.sent)

    async def test_mismatched_route_prevents_terminal_delivery(self):
        self.responses=[fixture.CALL]
        driver=fixture.fixture.FixtureDriver
        original=driver._is_url_at_conversation
        def verify(d,url,cid):
            if self.sent:return False
            return original(d,url,cid)
        with patch.object(driver,"_is_url_at_conversation",verify):
            r=await self.bridge_post(fixture.BODY)
            raw=await r.text()
        self.assertIn("conversation_route_unverified",raw)
        self.assertNotIn("[DONE]",raw)
        rows=[json.loads(line[6:]) for line in raw.splitlines() if line.startswith("data: {")]
        self.assertFalse(any(c.get("delta",{}).get("tool_calls") for f in rows for c in f.get("choices",[])))
        self.assertEqual(len(self.sent),1)

    async def test_responses_api_carries_same_identity(self):
        self.responses=[fixture.ANSWER]
        tool={"type":"function",**fixture.BODY["tools"][0]["function"]}
        r=await self.responses_post({"input":"fixture request","tools":[tool]})
        self.assertEqual(r.status,200,await r.text())
        obj=await r.json()
        self.assertEqual(obj["conversation_id"],self.sent[0][1])
        self.assertEqual(obj["conversation_url"],"https://chatgpt.com/c/"+obj["conversation_id"])

for name in dir(fixture.BridgeHTTPTests):
    if name.startswith("test_") and name not in WarningHTTPTests.__dict__:
        setattr(WarningHTTPTests,name,None)
