import unittest
from unittest.mock import AsyncMock, MagicMock
from chatgpt_web2api.chatgpt_dom import ChatGPTDom

class Insert(unittest.IsolatedAsyncioTestCase):
    async def test_focus_and_empty_probe_single_read(self):
        d=MagicMock()
        d._js_strict=AsyncMock(return_value={"target":"composer","empty":True})
        d._cdp=AsyncMock(return_value={})
        d._verify_composer_text=AsyncMock(return_value=True)
        self.assertEqual(await ChatGPTDom(d).type_message("fixture"),"fixture")
        d._js_strict.assert_awaited_once()
        d._cdp.assert_awaited_once_with("Input.insertText",{"text":"fixture"},timeout=15,_retry=False)
        d._verify_composer_text.assert_awaited_once()

    async def test_unfocused_composer_cannot_insert(self):
        from chatgpt_web2api.cdp_driver import SendReadinessError
        d=MagicMock()
        d._js_strict=AsyncMock(return_value=None)
        d._cdp=AsyncMock()
        d._capture_selector_diagnostic=AsyncMock()
        with self.assertRaises(SendReadinessError):
            await ChatGPTDom(d).type_message("fixture")
        d._cdp.assert_not_called()

    async def test_long(self):
        text = ("س"*4095 + "\r\n" + "🙂test\n"*9000)[:47670]
        driver = MagicMock()
        driver._js_strict = AsyncMock(return_value=True)
        driver._cdp = AsyncMock(return_value={})
        dom = ChatGPTDom(driver)
        await dom._insert_message(text, "fallback")
        calls = driver._cdp.await_args_list
        self.assertEqual(len(calls), 12)
        self.assertEqual("".join(c.args[1]["text"] for c in calls), text)
        self.assertTrue(all(c.kwargs["_retry"] is False for c in calls))
        driver._cdp = AsyncMock(side_effect=[{},TimeoutError()])
        with self.assertRaises(TimeoutError):
            await dom._insert_message(text, "fallback")
        self.assertEqual(driver._cdp.await_count, 2)


    async def test_long_contenteditable_uses_one_insertion(self):
        text = ("سؤال\r\n" + "🙂" * 8000) * 6
        driver = MagicMock()
        driver._js_with_data_strict = AsyncMock(return_value=True)
        dom = ChatGPTDom(driver)
        await dom._insert_message(text, "composer")
        driver._js_with_data_strict.assert_awaited_once()
        js, data = driver._js_with_data_strict.await_args.args
        self.assertIn("range.selectNodeContents(el)", js)
        self.assertEqual(data["text"], text.replace("\r\n", "\n"))
        driver._cdp.assert_not_called()

    async def test_verifier_reports_empty_editor(self):
        driver = MagicMock()
        driver._js_strict = AsyncMock(return_value="")
        with self.assertLogs("chatgpt_web2api.chatgpt_dom", level="WARNING") as logs:
            self.assertFalse(await ChatGPTDom(driver)._verify_composer_text("#editor", "سلام"))
        self.assertIn("actual_chars=0 first_difference=0", logs.output[0])

    async def test_verifier_preserves_multiline_text(self):
        driver = MagicMock()
        driver._js_strict = AsyncMock(return_value="سلام\n\n  code\n")
        self.assertTrue(await ChatGPTDom(driver)._verify_composer_text("#editor", "سلام\r\n\r\n  code"))
        self.assertFalse(await ChatGPTDom(driver)._verify_composer_text("#editor", "سلام\n\ncode"))

    async def test_send_dispatches_one_click_without_replay(self):
        driver = MagicMock()
        driver._js_with_data_strict = AsyncMock(return_value='{"status":"ready","x":14,"y":22}')
        driver._cdp = AsyncMock(return_value={})
        dom = ChatGPTDom(driver)
        await dom.click_send()
        self.assertEqual([call.args[1]["type"] for call in driver._cdp.await_args_list],
                         ["mousePressed", "mouseReleased"])
        self.assertTrue(all(call.kwargs["_retry"] is False for call in driver._cdp.await_args_list))
        driver._cdp = AsyncMock(side_effect=TimeoutError())
        with self.assertRaises(TimeoutError):
            await dom.click_send()
        driver._cdp.assert_awaited_once()

    async def test_send_waits_for_readiness_event_and_rechecks_coordinates(self):
        from unittest.mock import patch
        d=MagicMock()
        d._foreground_lease=None
        d._submission_guard=AsyncMock()
        d._js_with_data_strict=AsyncMock(side_effect=[
            '{"status":"send button absent, disabled, or covered"}',
            '{"status":"ready","x":14,"y":22}'])
        d._cdp=AsyncMock(return_value={})
        with patch("chatgpt_web2api.dom_wait.wait_dom",new_callable=AsyncMock,return_value=True) as wait:
            await ChatGPTDom(d).click_send()
        wait.assert_awaited_once()
        d._submission_guard.assert_awaited_once_with(d)
        self.assertEqual(d._js_with_data_strict.await_count,2)
        self.assertEqual(d._cdp.await_count,2)

    async def test_send_timeout_does_not_click(self):
        from unittest.mock import patch
        from chatgpt_web2api.cdp_driver import SendReadinessError
        d=MagicMock()
        d._js_with_data_strict=AsyncMock(return_value='{"status":"send button absent, disabled, or covered"}')
        d._cdp=AsyncMock()
        with patch("chatgpt_web2api.dom_wait.wait_dom",new_callable=AsyncMock,return_value=False):
            with self.assertRaises(SendReadinessError):
                await ChatGPTDom(d).click_send()
        d._cdp.assert_not_called()

    async def test_send_readiness_lost_after_event_does_not_click(self):
        from unittest.mock import patch
        from chatgpt_web2api.cdp_driver import SendReadinessError
        d=MagicMock()
        d._foreground_lease=None
        d._submission_guard=None
        d._js_with_data_strict=AsyncMock(return_value='{"status":"send button absent, disabled, or covered"}')
        d._cdp=AsyncMock()
        with patch("chatgpt_web2api.dom_wait.wait_dom",new_callable=AsyncMock,return_value=True):
            with self.assertRaises(SendReadinessError):
                await ChatGPTDom(d).click_send()
        d._cdp.assert_not_called()

    async def test_native_paste_with_text_or_attachment(self):
        from unittest.mock import patch
        from chatgpt_web2api.chatgpt_dom import ATTACHMENT_PROMPT

        for attachment in (False, True):
            with self.subTest(attachment=attachment):
                driver = MagicMock()
                driver._cdp = AsyncMock(return_value={})
                states = ["text", "empty", "empty"]
                states.extend(["attachment", "attachment"] if attachment else ["text"])
                driver._js_with_data_strict = AsyncMock(side_effect=states)
                driver._verify_composer_text = AsyncMock(return_value=True)
                dom = ChatGPTDom(driver)
                with patch.object(dom, "_write_windows_clipboard", new_callable=AsyncMock) as copy:
                    with patch("chatgpt_web2api.chatgpt_dom.asyncio.sleep", new_callable=AsyncMock):
                        sent = await dom._paste_message("متن\n🙂", "composer")
                copy.assert_awaited_once_with("متن\n🙂")
                self.assertEqual(sent, ATTACHMENT_PROMPT if attachment else "متن\n🙂")
                calls = driver._cdp.await_args_list
                paste = [c.args[1] for c in calls if c.args[1].get("code") == "KeyV"]
                self.assertEqual([e["type"] for e in paste], ["rawKeyDown", "keyUp"])
                self.assertTrue(all(e["modifiers"] == 2 for e in paste))
                writes = [c.args[1]["text"] for c in calls if c.args[0] == "Input.insertText"]
                self.assertEqual(writes, [ATTACHMENT_PROMPT] if attachment else [])
