import os
import unittest
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer

from chatgpt_web2api.api_server import APIServer
from chatgpt_web2api.config import Config
from chatgpt_web2api.service import Service


class ServerDeploymentTests(unittest.IsolatedAsyncioTestCase):
    async def test_missing_key_aborts_before_browser_start(self):
        with patch.dict(os.environ, {"W2A_REQUIRE_API_KEY": "1", "W2A_API_KEYS": " , "}):
            config = Config.load("/nonexistent")
        with patch("chatgpt_web2api.service.ChromeProcess") as chrome:
            with self.assertRaisesRegex(RuntimeError, "W2A_REQUIRE_API_KEY"):
                await Service(config).start()
        chrome.assert_not_called()

    async def test_server_routes_require_bearer_key(self):
        config = Config()
        config.server.require_api_key = True
        config.server.api_keys = ["secret"]
        api = APIServer(config, None)

        async with TestClient(TestServer(api.app)) as client:
            for path in ("/", "/health", "/v1/models", "/v1/projects"):
                for suffix, headers in (("", {}), ("?key=secret", {}),
                                        ("", {"Authorization": "Bearer wrong"})):
                    async with client.get(path + suffix, headers=headers) as response:
                        self.assertEqual(response.status, 401, path)
            for path in ("/v1/chat/completions", "/chat/completions"):
                async with client.post(path, json={}) as response:
                    self.assertEqual(response.status, 401, path)

            async with client.post(
                "/v1/chat/completions", json={}, headers={"Authorization": "Bearer secret"}
            ) as response:
                self.assertEqual(response.status, 400)
