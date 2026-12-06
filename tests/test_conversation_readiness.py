import unittest
from unittest.mock import AsyncMock, MagicMock, patch
from chatgpt_web2api.cdp_driver import CDPDriver

CID="6b155368-db04-83ed-b6a1-49e50c90eb7d"
URL="https://chatgpt.com/c/"+CID
FLAGS=dict.fromkeys(("route","document_ready","document_changed","editor_present","editor_editable","editor_empty","history_visible","idle","signed_in","no_challenge"),True)

class ConversationReadinessTests(unittest.IsolatedAsyncioTestCase):
    def driver(self, reads):
        d=MagicMock()
        d._current_conv_id="old"
        d._js_strict=AsyncMock(side_effect=reads)
        d._cdp=AsyncMock(return_value={})
        d._conversation_readiness_probe=CDPDriver._conversation_readiness_probe
        d._is_url_at_conversation=CDPDriver._is_url_at_conversation
        return d

    async def test_verified_same_tab_reuses_without_reload(self):
        d=self.driver([FLAGS,URL])
        await CDPDriver.navigate_conversation(d,CID)
        d._cdp.assert_not_called()
        self.assertEqual(d._current_conv_id,CID)

    async def test_other_chat_requires_navigation_and_new_document(self):
        d=self.driver([{**FLAGS,"route":False},123,URL])
        with patch("chatgpt_web2api.dom_wait.wait_dom",AsyncMock(return_value=True)) as w:
            await CDPDriver.navigate_conversation(d,CID)
            self.assertIn("performance.timeOrigin!==123",w.await_args.args[1])
        d._cdp.assert_awaited_once_with("Page.navigate",{"url":URL},_retry=False)
        self.assertEqual(d._current_conv_id,CID)

    async def test_same_chat_busy_never_reloads_or_sends(self):
        busy={**FLAGS,"idle":False}
        d=self.driver([busy,busy])
        with patch("chatgpt_web2api.dom_wait.wait_dom",AsyncMock(return_value=False)):
            with self.assertRaisesRegex(RuntimeError,"idle"):
                await CDPDriver.navigate_conversation(d,CID)
        self.assertIsNone(d._current_conv_id)
        d._cdp.assert_not_called()

    async def test_wrong_final_url_rejected(self):
        d=self.driver([FLAGS,"https://chatgpt.com/c/other"])
        with self.assertRaisesRegex(RuntimeError,"displaced"):
            await CDPDriver.navigate_conversation(d,CID)
        self.assertIsNone(d._current_conv_id)

    async def test_invalid_id_rejected(self):
        d=self.driver([])
        with self.assertRaises(ValueError):
            await CDPDriver.navigate_conversation(d,"not-id")
        d._cdp.assert_not_called()

    def test_strict_origin_and_new_turn_selector(self):
        self.assertTrue(CDPDriver._is_url_at_conversation(URL,CID))
        self.assertFalse(CDPDriver._is_url_at_conversation("https://chatgpt.com.evil.example/c/"+CID,CID))
        self.assertFalse(CDPDriver._is_url_at_conversation("http://chatgpt.com/c/"+CID,CID))
        probe=CDPDriver._conversation_readiness_probe(CID)
        for t in ("data-turn-key","data-message-author-role","history_visible","editor_empty","no_challenge","stop-button"):
            self.assertIn(t,probe)
