import asyncio
import json
import unittest
from unittest.mock import MagicMock

from chatgpt_web2api.identity_listener import CaptureScope, IdentityListener, hash_sent_text


class IdentityCapture(unittest.IsolatedAsyncioTestCase):
    async def test_observed_post_normalized_match_and_mismatch(self):
        expected = " cafe\u0301\r\nfoo\u00a0bar\r\n"
        for text, should_match in [
            ("café\nfoo bar", True),
            ("café\nfoo baz", False),
            ("café\nfoobar", False),
        ]:
            listener = IdentityListener(MagicMock())
            scope = CaptureScope(listener, hash_sent_text(expected), None, None, 1, expected)
            scope._arm()
            listener._active_scope = scope
            uuid = "00000000-0000-0000-0000-000000000001"
            payload = {"action": "next", "messages": [
                {"id": uuid, "author": {"role": "user"}, "content": {"parts": [text]}}]}
            request = {"url": "https://chatgpt.com/backend-api/f/conversation?fixture=true",
                       "method": "POST", "postData": json.dumps(payload)}
            listener._on_request_will_be_sent({"params": {"request": request}})
            await asyncio.sleep(0)
            self.assertEqual(scope.send_posts, 1)
            self.assertEqual(scope.future.done(), should_match)
            if should_match:
                self.assertEqual(scope.future.result().uuid, uuid)
            else:
                self.assertIn("text_mismatch expected_chars=12 actual_chars=", scope.capture_reason)
                self.assertIn("first_difference=", scope.capture_reason)
            scope.close()

    async def test_reformatted_post_requires_single_request_and_its_own_2xx(self):
        for status, response_id, count, matches in [
            (200, "request", 1, True),
            (400, "request", 1, False),
            (200, "different", 1, False),
            (200, "request", 2, False),
        ]:
            listener = IdentityListener(MagicMock())
            scope = listener.arm_capture_scope(expected_text_hash=hash_sent_text("input"),
                                                expected_text="input", conversation_id=None,
                                                target_id="tab")
            uuid = "00000000-0000-0000-0000-000000000001"
            payload = {"action": "next", "messages": [
                {"id": uuid, "author": {"role": "user"}, "content": {"parts": ["different"]}}]}
            request = {"url": "https://chatgpt.com/backend-api/f/conversation",
                       "method": "POST", "postData": json.dumps(payload)}
            for index in range(count):
                listener._on_request_will_be_sent({"params": {"request": request,
                    "requestId": "request" if index == 0 else "second"}})
            listener._on_response_received({"params": {"requestId": response_id,
                                                        "response": {"status": status}}})
            await asyncio.sleep(0)
            result = await listener.wait_for_captured_uuid(timeout=0)
            self.assertEqual(result, uuid if matches else None)
            scope.close()

    async def test_input_guard_strict_does_not_accept_changed_protocol(self):
        from unittest.mock import patch
        expected='{"protocol":"kestrel-json-v1","request":{"messages":[{"content":"original"}]}}'
        for mode,actual,should_accept in (
            ("audit",expected.replace("original","changed"),True),
            ("strict",expected.replace("original","changed"),False),
            ("strict",expected.replace("original","bad"+chr(92)+"_escape"),False),
            ("strict",json.dumps(json.loads(expected),indent=2),True),
        ):
            with self.subTest(mode=mode,accept=should_accept),patch.dict("os.environ",{"KESTREL_INPUT_GUARD":mode}):
                listener=IdentityListener(MagicMock())
                scope=listener.arm_capture_scope(expected_text_hash=hash_sent_text(expected),
                    expected_text=expected,conversation_id=None,target_id="tab")
                uid="00000000-0000-0000-0000-000000000001"
                payload={"action":"next","messages":[{"id":uid,"author":{"role":"user"},"content":{"parts":[actual]}}]}
                listener._on_request_will_be_sent({"params":{"requestId":"fixture","request":{
                    "url":"https://chatgpt.com/backend-api/f/conversation","method":"POST","postData":json.dumps(payload)}}})
                listener._on_response_received({"params":{"requestId":"fixture","response":{"status":200}}})
                await asyncio.sleep(0)
                result=await listener.wait_for_captured_uuid(timeout=.1)
                self.assertEqual(result,uid if should_accept else None)
                if not should_accept:self.assertTrue(scope.capture_reason.startswith("input_guard_"))
                scope.close()

    async def test_stream_open_timeout_reads_same_completed_body_once(self):
        import base64
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from chatgpt_web2api.identity_listener import STREAM_OPEN_TIMEOUT
        cid="00000000-0000-0000-0000-000000000001"
        uid="00000000-0000-0000-0000-000000000002"
        mid="00000000-0000-0000-0000-000000000003"
        events=[{"type":"input_message","input_message":{"id":uid},"conversation_id":cid},
                {"conversation_id":cid,"message":{"id":mid,"author":{"role":"assistant"},
                   "channel":"final","recipient":"all","status":"finished_successfully","end_turn":True,
                   "content":{"content_type":"text","parts":["fixture response"]}}}]
        raw="".join("data: "+json.dumps(e)+"\n\n" for e in events)+"data: [DONE]\n\n"
        for mode in ("timeout","protocol_error","plain"):
            with self.subTest(mode=mode):
                driver=SimpleNamespace(_ws=object(),is_connected=True,_target_id="tab")
                listener=IdentityListener(driver)
                scope=listener.arm_capture_scope(expected_text_hash=hash_sent_text("input"),
                    expected_text="input",conversation_id=cid,target_id="tab")
                scope.send_posts=1;scope.observed_request_id="wire";scope.observed_status=200
                scope.network.opening=True
                async def cdp(method,params,**kwargs):
                    self.assertEqual(params,{"requestId":"wire"})
                    self.assertFalse(kwargs["_retry"])
                    if method=="Network.streamResourceContent":
                        self.assertEqual(kwargs["timeout"],STREAM_OPEN_TIMEOUT)
                        # Simulate fragments emitted by a timed-out open call.
                        listener._on_data_received({"params":{"requestId":"wire","data":base64.b64encode(b"unanchored").decode()}})
                        listener._on_loading_finished({"params":{"requestId":"wire"}})
                        if mode=="timeout":raise TimeoutError()
                        return {"error":{"code":-32000}}
                    self.assertEqual(method,"Network.getResponseBody")
                    self.assertTrue(scope.network.loading_finished)
                    return {"result":{"body":raw if mode=="plain" else base64.b64encode(raw.encode()).decode(),
                                      "base64Encoded":mode!="plain"}}
                driver._cdp=AsyncMock(side_effect=cdp)
                await listener._open_network_stream(scope,"wire")
                self.assertEqual(scope.network.result(uid),(cid,"fixture response"))
                self.assertEqual(scope.network.bytes,len(raw.encode()))
                self.assertEqual([x.args[0] for x in driver._cdp.await_args_list],
                                 ["Network.streamResourceContent","Network.getResponseBody"])
                scope.close()

    async def test_cached_body_never_accepted_after_identity_drift_or_missing_done(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        for case in ("drift","multiple","missing_done","loading_failed"):
            with self.subTest(case=case):
                driver=SimpleNamespace(_ws=object(),is_connected=True,_target_id="tab")
                listener=IdentityListener(driver)
                scope=listener.arm_capture_scope(expected_text_hash=hash_sent_text("input"),
                    expected_text="input",conversation_id=None,target_id="tab")
                scope.send_posts=1;scope.observed_request_id="wire";scope.observed_status=200
                scope.network.opening=True
                async def cdp(method,params,**kwargs):
                    if method=="Network.streamResourceContent":
                        if case=="drift":driver._ws=object()
                        if case=="multiple":scope.send_posts=2
                        if case=="loading_failed":
                            listener._on_loading_failed({"params":{"requestId":"wire"}})
                        else:listener._on_loading_finished({"params":{"requestId":"wire"}})
                        raise TimeoutError()
                    return {"result":{"body":"data: {}\n\n","base64Encoded":False}}
                driver._cdp=AsyncMock(side_effect=cdp)
                await listener._open_network_stream(scope,"wire")
                self.assertIsNotNone(scope.network.failed)
                self.assertFalse(scope.network.done)
                self.assertEqual(driver._cdp.await_count,2 if case=="missing_done" else 1)
                scope.close()

    async def test_normal_capture_never_fetches_cached_body(self):
        import base64
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        driver=SimpleNamespace(_ws=object(),is_connected=True,_target_id="tab")
        listener=IdentityListener(driver)
        scope=listener.arm_capture_scope(expected_text_hash=hash_sent_text("input"),
            expected_text="input",conversation_id=None,target_id="tab")
        scope.send_posts=1;scope.observed_request_id="wire";scope.observed_status=200
        scope.network.opening=True
        driver._cdp=AsyncMock(return_value={"result":{"bufferedData":base64.b64encode(b"data: [DONE]\n\n").decode()}})
        await listener._open_network_stream(scope,"wire")
        self.assertTrue(scope.network.done)
        driver._cdp.assert_awaited_once()
        scope.close()
