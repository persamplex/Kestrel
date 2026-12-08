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
