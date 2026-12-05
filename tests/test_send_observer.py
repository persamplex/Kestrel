"""Readiness observer cannot authorize a click without a fresh hit-test."""
import os
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
from chatgpt_web2api.chatgpt_dom import ChatGPTDom
from chatgpt_web2api.cdp_driver import SendReadinessError

READY='{"status":"ready","x":14,"y":22}'
NOT_READY='{"status":"send button absent, disabled, or covered"}'

class SendObserverTests(unittest.IsolatedAsyncioTestCase):
    def make(self, states):
        d=MagicMock()
        d._js_with_data_strict=AsyncMock(side_effect=states)
        d._cdp=AsyncMock(return_value={})
        return d

    async def test_observer_then_fresh_hit_test(self):
        d=self.make([NOT_READY,READY])
        with patch.dict(os.environ,{"KESTREL_SEND_READY_OBSERVER":"1","W2A_DOM_FUNCTION_SEND":"0","W2A_STANDARD_SUBMIT":"0"}), patch("chatgpt_web2api.dom_wait.wait_dom",AsyncMock(return_value=True)) as wait:
            await ChatGPTDom(d).click_send()
        wait.assert_awaited_once()
        self.assertIn("status==='ready'",wait.await_args.args[1])
        self.assertEqual(d._js_with_data_strict.await_count,2)
        self.assertEqual([x.args[1]["type"] for x in d._cdp.await_args_list],["mousePressed","mouseReleased"])
        self.assertTrue(all(x.kwargs["_retry"] is False for x in d._cdp.await_args_list))

    async def test_stale_observer_result_never_clicks(self):
        d=self.make([NOT_READY,NOT_READY,READY])
        with patch.dict(os.environ,{"KESTREL_SEND_READY_OBSERVER":"1","W2A_DOM_FUNCTION_SEND":"0","W2A_STANDARD_SUBMIT":"0"}), patch("chatgpt_web2api.dom_wait.wait_dom",AsyncMock(return_value=True)) as wait:
            await ChatGPTDom(d).click_send()
        self.assertEqual(wait.await_count,2)
        self.assertEqual(d._js_with_data_strict.await_count,3)
        self.assertEqual(d._cdp.await_count,2)

    async def test_timeout_remains_fail_closed(self):
        d=self.make([NOT_READY])
        with patch.dict(os.environ,{"KESTREL_SEND_READY_OBSERVER":"1"}), patch("chatgpt_web2api.chatgpt_dom.SEND_BUTTON_POLL_MAX_WAIT_S",0):
            with self.assertRaises(SendReadinessError):
                await ChatGPTDom(d).click_send()
        d._cdp.assert_not_awaited()

    async def test_ready_path_never_waits(self):
        d=self.make([READY])
        with patch.dict(os.environ,{"KESTREL_SEND_READY_OBSERVER":"1","W2A_DOM_FUNCTION_SEND":"0","W2A_STANDARD_SUBMIT":"0"}), patch("chatgpt_web2api.dom_wait.wait_dom",AsyncMock()) as wait:
            await ChatGPTDom(d).click_send()
        wait.assert_not_awaited()
        self.assertEqual(d._js_with_data_strict.await_count,1)

    async def test_uncertain_click_not_replayed(self):
        d=self.make([NOT_READY,READY])
        d._cdp.side_effect=TimeoutError()
        with patch.dict(os.environ,{"KESTREL_SEND_READY_OBSERVER":"1","W2A_DOM_FUNCTION_SEND":"0","W2A_STANDARD_SUBMIT":"0"}), patch("chatgpt_web2api.dom_wait.wait_dom",AsyncMock(return_value=True)):
            with self.assertRaises(TimeoutError):
                await ChatGPTDom(d).click_send()
        d._cdp.assert_awaited_once()

if __name__=="__main__":
    unittest.main()
