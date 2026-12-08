"""Regression tests: a verified original SSE wins over the helper Promise."""
import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from chatgpt_web2api.cdp_driver import CDPDriver
from chatgpt_web2api.identity_listener import IdentityListener, hash_sent_text
from chatgpt_web2api.network_reply import NetworkReplyError

USER_ID = "00000000-0000-0000-0000-000000000001"
CID = "00000000-0000-0000-0000-000000000002"
OTHER = "00000000-0000-0000-0000-000000000003"

def post(listener, text="hello", request_id="wire-1"):
    data = {"action": "next", "messages": [
        {"id": USER_ID, "author": {"role": "user"}, "content": {"parts": [text]}}]}
    listener._on_request_will_be_sent({"params": {"requestId": request_id, "request": {
        "url": "https://chatgpt.com/backend-api/f/conversation",
        "method": "POST", "postData": json.dumps(data)}}})

def finish(scope, *, input_id=USER_ID, cid=CID, done=True):
    n = scope.network
    n.started = True
    scope.observed_status = 200
    events = [
        {"type": "input_message", "input_message": {"id": input_id}, "conversation_id": cid},
        {"conversation_id": cid, "message": {"id": OTHER, "author": {"role": "assistant"},
            "channel": "final", "recipient": "all", "status": "finished_successfully",
            "end_turn": True, "content": {"content_type": "text", "parts": ["PONG"]}}}]
    for event in events:
        n.feed(("data: "+json.dumps(event)+"\n\n").encode())
    if done:
        n.feed(b"data: [DONE]\n\n")
    else:
        n.fail("stream_ended_without_done")

class ConcurrentSSE(unittest.IsolatedAsyncioTestCase):
    async def test_helper_pending_js_error_and_timeout(self):
        for status in ("pending", "javascript_exception", "submission_timeout"):
            with self.subTest(status=status):
                release = asyncio.Event()
                d = SimpleNamespace(_current_conv_id=None, _target_id="tab", _ws=object(), is_connected=True,
                    _foreground_lease=None, _submission_guard=AsyncMock(), _breakers=None,
                    _console_diagnostics=MagicMock(), _assert_owned_tab_required=MagicMock())
                listener = d._identity_listener = IdentityListener(d)
                listener._ready = True
                async def cdp(method, args, **kwargs):
                    self.assertEqual(method, "Runtime.evaluate")
                    self.assertFalse(kwargs["_retry"])
                    scope = listener._active_scope
                    post(listener)
                    async def response():
                        await asyncio.sleep(.01)
                        finish(scope)
                    asyncio.create_task(response())
                    if status == "pending":
                        await release.wait()
                    elif status == "submission_timeout":
                        raise TimeoutError()
                    else:
                        return {"result": {"exceptionDetails": {"text":"fixture"}}}
                    return {"result": {"result": {"value": {"status": "clicked_unconfirmed"}}}}
                d._cdp = AsyncMock(side_effect=cdp)
                async def collect():
                    with patch("chatgpt_web2api.dom_wait.wait_dom", new=AsyncMock(return_value=True)):
                        return [c async for c in CDPDriver.send_and_stream(d, "hello", timeout=4)]
                chunks = await asyncio.wait_for(collect(), 2)
                self.assertEqual([x.delta for x in chunks], ["PONG", ""])
                self.assertEqual(chunks[-1].finish_reason, "stop")
                self.assertEqual(d._current_conv_id, CID)
                self.assertEqual(d._cdp.await_count, 1)
                if status == "pending":
                    self.assertEqual(len(d._pending_send_helpers), 1)
                release.set()
                await asyncio.gather(*list(d._pending_send_helpers))

    async def test_terminal_snapshot_recovery_without_resending(self):
        import time
        from chatgpt_web2api.kestrel import active_trace
        d=SimpleNamespace(_current_conv_id=CID,_target_id="tab",_ws=object(),is_connected=True,
            _foreground_lease=None,_submission_guard=AsyncMock(),_breakers=None,
            _console_diagnostics=MagicMock(),_assert_owned_tab_required=MagicMock(),
            _is_url_at_conversation=CDPDriver._is_url_at_conversation,
            _js_strict=AsyncMock(side_effect=lambda expr,**kw:123.0 if expr=="performance.timeOrigin" else "https://chatgpt.com/c/"+CID),
            ensure_token=AsyncMock(return_value="fixture"),
            _js_with_data_strict=AsyncMock(side_effect=[
                json.dumps({"status":"public_end_turn_pending","mid":OTHER}),
                json.dumps({"status":"matched","cid":CID,"uid":USER_ID,"mid":OTHER,"text":"verified final"})]))
        listener=d._identity_listener=IdentityListener(d)
        listener._ready=True
        async def cdp(method,args,**kwargs):
            scope=listener._active_scope
            post(listener)
            await asyncio.sleep(.01)
            n=scope.network
            scope.observed_status=200
            n.started=True
            for event in ({"type":"input_message","input_message":{"id":USER_ID},"conversation_id":CID},
                {"conversation_id":CID,"message":{"id":OTHER,"author":{"role":"assistant"},
                  "channel":"final","recipient":"all","status":"in_progress","end_turn":False,
                  "content":{"content_type":"text","parts":["{"]}}},
                {"o":"append","p":"/message/content/missing","v":"unverified text fragment"}):
                n.feed(("data: "+json.dumps(event)+"\n\n").encode())
            n.feed(b"data: [DONE]\n\n")
            return {"result":{"result":{"value":{"status":"clicked_unconfirmed"}}}}
        d._cdp=AsyncMock(side_effect=cdp)
        token=active_trace.set({"id":"fixture","marks":{"received":time.monotonic()}})
        try:
            with patch("chatgpt_web2api.dom_wait.wait_dom",new=AsyncMock(return_value=True)):
                chunks=[c async for c in CDPDriver.send_and_stream(d,"hello",timeout=8,buffered=True)]
            self.assertEqual(chunks[-1].final_text,"verified final")
            self.assertEqual(chunks[-1].finish_reason,"stop")
            self.assertEqual(d._cdp.await_count,1)
            self.assertEqual(d._js_with_data_strict.await_count,2)
            self.assertTrue(active_trace.get()["bridge_terminal_recovered"])
        finally:active_trace.reset(token)
        await asyncio.gather(*list(d._pending_send_helpers))

    async def test_rate_limit_retry_after_from_original_post_before_and_after_identity(self):
        from chatgpt_web2api.cdp_driver import RateLimitError
        for late in (False,True):
            with self.subTest(late=late):
                d=SimpleNamespace(_current_conv_id=None,_target_id="tab",_ws=object(),is_connected=True,
                    _foreground_lease=None,_submission_guard=AsyncMock(),_breakers=None,
                    _console_diagnostics=MagicMock(),_assert_owned_tab_required=MagicMock())
                listener=d._identity_listener=IdentityListener(d)
                listener._ready=True
                async def cdp(method,args,**kwargs):
                    post(listener)
                    if late:
                        await asyncio.sleep(.02)
                    listener._on_response_received({"params":{"requestId":"wire-1",
                        "response":{"status":429,"headers":{"Retry-After":"127"}}}})
                    return {"result":{"result":{"value":{"status":"clicked_unconfirmed"}}}}
                d._cdp=AsyncMock(side_effect=cdp)
                with patch("chatgpt_web2api.dom_wait.wait_dom",new=AsyncMock(return_value=True)):
                    with self.assertRaises(RateLimitError) as ctx:
                        async for _ in CDPDriver.send_and_stream(d,"hello",timeout=4):pass
                    self.assertEqual(ctx.exception.retry_after,127)
                    self.assertEqual(d._cdp.await_count,1)

    async def test_invalid_identity_and_no_done_fail_closed(self):
        for case in ("input_mismatch", "conversation_mismatch", "multiple", "no_done", "socket_drift"):
            with self.subTest(case=case):
                d = SimpleNamespace(_current_conv_id=CID if case=="conversation_mismatch" else None,
                    _target_id="tab", _ws=object(), is_connected=True, _foreground_lease=None,
                    _submission_guard=AsyncMock(), _breakers=None,
                    _console_diagnostics=MagicMock(), _assert_owned_tab_required=MagicMock())
                listener = d._identity_listener = IdentityListener(d)
                listener._ready = True
                async def cdp(method, args, **kwargs):
                    scope=listener._active_scope
                    post(listener)
                    if case=="multiple":
                        post(listener,request_id="wire-2")
                    await asyncio.sleep(0)
                    if case=="socket_drift":
                        d._ws=object()
                    finish(scope,input_id=OTHER if case=="input_mismatch" else USER_ID,
                           cid=OTHER if case=="conversation_mismatch" else CID,
                           done=case!="no_done")
                    return {"result": {"result": {"value": {"status": "clicked_unconfirmed"}}}}
                d._cdp=AsyncMock(side_effect=cdp)
                with patch("chatgpt_web2api.dom_wait.wait_dom",new=AsyncMock(return_value=True)):
                    with self.assertRaises(NetworkReplyError):
                        async for _ in CDPDriver.send_and_stream(d, "hello", timeout=.2):
                            self.fail("unverified response delivered")
                self.assertEqual(d._cdp.await_count,1)
                await asyncio.gather(*list(d._pending_send_helpers))

    async def test_reformatted_identity_resolves_on_both_event_orders(self):
        for http_first in (True,False):
            listener=IdentityListener(MagicMock())
            scope=listener.arm_capture_scope(expected_text_hash=hash_sent_text("hello"),
                expected_text="hello",conversation_id=None,target_id="tab")
            post(listener,text="reformatted")
            if not http_first:
                await asyncio.sleep(0)
                self.assertFalse(scope.future.done())
            listener._on_response_received({"params":{"requestId":"wire-1","response":{"status":200}}})
            uuid=await asyncio.wait_for(listener.wait_for_captured_uuid(timeout=5),.2)
            self.assertEqual(uuid,USER_ID)
            scope.close()

    async def test_upstream_413_is_classified_without_replay(self):
        for early in (True,False):
            with self.subTest(early=early):
                d=SimpleNamespace(_current_conv_id=None,_target_id="tab",_ws=object(),is_connected=True,
                    _foreground_lease=None,_submission_guard=AsyncMock(),_breakers=None,
                    _console_diagnostics=MagicMock(),_assert_owned_tab_required=MagicMock())
                listener=d._identity_listener=IdentityListener(d)
                listener._ready=True
                async def cdp(method,args,**kwargs):
                    scope=listener._active_scope
                    post(listener)
                    if not early:await asyncio.sleep(0)
                    listener._on_response_received({"params":{"requestId":"wire-1","response":{"status":413}}})
                    return {"result":{"result":{"value":{"status":"clicked_unconfirmed"}}}}
                d._cdp=AsyncMock(side_effect=cdp)
                with patch("chatgpt_web2api.dom_wait.wait_dom",new=AsyncMock(return_value=True)):
                    with self.assertRaises(NetworkReplyError) as ctx:
                        async for _ in CDPDriver.send_and_stream(d,"hello",timeout=1):
                            self.fail("rejected response delivered")
                self.assertEqual(ctx.exception.reason,"upstream_payload_too_large")
                self.assertEqual(d._cdp.await_count,1)
                await asyncio.gather(*list(d._pending_send_helpers))
