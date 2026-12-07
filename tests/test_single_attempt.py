"""Contract tests for fail-closed, isolated request execution."""
import json
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
from aiohttp import web
from chatgpt_web2api.api_server import APIServer
from chatgpt_web2api.config import Config


class Attempts(unittest.IsolatedAsyncioTestCase):
    def make(self):
        driver = MagicMock()
        driver.navigate_new_chat = AsyncMock()
        api = APIServer(Config(), driver)
        api._warm_enabled = False
        request = MagicMock(headers={})
        request.get.side_effect = {}.get
        return driver, api, request

    async def test_duplicate_after_failure(self):
        for stream in (True, False):
            with self.subTest(stream=stream):
                driver, api, request = self.make()
                request.json = AsyncMock(return_value={"stream":stream,"messages":[{"role":"user","content":"test"}]})
                failure = web.StreamResponse()
                failure["send_failed"] = True
                api._stream_response = AsyncMock(return_value=failure)
                api._full_response = AsyncMock(side_effect=RuntimeError("test failure"))
                with patch("chatgpt_web2api.api_server.MutationLock", return_value=MagicMock()), patch("chatgpt_web2api.model_modes.UI") as ui:
                    ui.return_value.set_effort = AsyncMock()
                    await api._handle_chat(request)
                    blocked = await api._handle_chat(request)
                self.assertEqual(blocked.status,422)
                driver.navigate_new_chat.assert_awaited_once()
                self.assertEqual(api._stream_response.await_count + api._full_response.await_count, 1)

    async def test_temporary_requests_do_not_share_conversation(self):
        driver, api, request = self.make()
        request.json = AsyncMock(return_value={"temporary_chat":True,"messages":[{"role":"user","content":"test"}]})
        api._full_response = AsyncMock(return_value=web.Response())
        with patch("chatgpt_web2api.api_server.MutationLock", return_value=MagicMock()), patch("chatgpt_web2api.model_modes.UI") as ui:
            ui.return_value.set_effort = AsyncMock()
            ui.return_value.unpersonalized = AsyncMock()
            for _ in range(2):
                self.assertEqual((await api._handle_chat(request)).status,200)
            self.assertEqual(ui.return_value.unpersonalized.await_count,2)
            self.assertEqual(ui.return_value.set_effort.await_count,2)
        self.assertEqual(driver.navigate_new_chat.await_count,2)
        for call in driver.navigate_new_chat.await_args_list:
            self.assertEqual(call.kwargs, {"temporary":True})

    async def test_shadow_alias_and_canonical_model(self):
        driver, api, request = self.make()
        models = json.loads((await api._handle_models(request)).text)["data"]
        self.assertIn("GPT-6.2-shadow-instant", [model["id"] for model in models])
        api._full_response = AsyncMock(return_value=web.Response())
        api._stream_response = AsyncMock(return_value=web.Response())
        body = {"model": "gpt_shadow", "temporary_chat": False,
                "messages": [{"role": "user", "content": "test"}]}
        with patch("chatgpt_web2api.api_server.MutationLock", return_value=MagicMock()), patch("chatgpt_web2api.model_modes.UI") as ui:
            ui.return_value.set_effort = AsyncMock()
            ui.return_value.unpersonalized = AsyncMock()
            request.json = AsyncMock(return_value=body)
            self.assertEqual((await api._handle_chat(request)).status, 200)
            request.json.return_value = {**body, "stream": True}
            self.assertEqual((await api._handle_chat(request)).status, 200)
            request.json.return_value = {**body, "conversation_id": "12345678-1234-1234-1234-123456789abc"}
            self.assertEqual((await api._handle_chat(request)).status, 400)
            self.assertEqual(ui.return_value.unpersonalized.await_count,2)
        self.assertEqual(driver.navigate_new_chat.await_count,2)
        self.assertEqual(api._full_response.await_args.args[1], "GPT-6.2-shadow-instant")
        self.assertEqual(api._stream_response.await_args.args[1], "GPT-6.2-shadow-instant")

    async def test_privacy_failure_prevents_send(self):
        from chatgpt_web2api.model_modes import ModeUnavailable
        driver, api, request = self.make()
        request.json=AsyncMock(return_value={"model":"GPT-6.2-shadow-instant","messages":[{"role":"user","content":"fixture"}]})
        api._full_response=AsyncMock()
        with patch("chatgpt_web2api.api_server.MutationLock",return_value=MagicMock()), patch("chatgpt_web2api.model_modes.UI") as ui:
            ui.return_value.set_effort=AsyncMock()
            ui.return_value.unpersonalized=AsyncMock(side_effect=ModeUnavailable("fixture privacy failure"))
            self.assertEqual((await api._handle_chat(request)).status,503)
        api._full_response.assert_not_awaited()
