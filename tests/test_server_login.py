import unittest

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer

from chatgpt_web2api.server_login import cdp_command, session_ready


class ServerLoginTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_checks_chatgpt_tabs_and_requires_positive_session(self):
        app = web.Application()
        logged_in = False
        probes = []

        async def list_pages(request):
            return web.json_response([
                {"type": "page", "url": "https://auth.openai.com/log-in"},
                {"type": "page", "url": "https://chatgpt.com.example.org/"},
                {"type": "page", "url": "https://chatgpt.com/",
                 "webSocketDebuggerUrl": f"ws://127.0.0.1:{request.url.port}/cdp"},
            ])

        async def websocket(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            command = await ws.receive_json()
            probes.append(command)
            await ws.send_json({"method": "Runtime.executionContextsCleared", "params": {}})
            await ws.send_json({"id": command["id"], "result": {"result": {"value": logged_in}}})
            await ws.close()
            return ws

        app.router.add_get("/json/list", list_pages)
        app.router.add_get("/cdp", websocket)
        async with TestServer(app) as server, aiohttp.ClientSession() as http:
            self.assertFalse(await session_ready(http, server.port))
            logged_in = True
            self.assertTrue(await session_ready(http, server.port))

        self.assertEqual(len(probes), 2)
        self.assertEqual(probes[0]["method"], "Runtime.evaluate")

    async def test_does_not_connect_to_remote_debugger(self):
        with self.assertRaisesRegex(ValueError, "Unexpected Chrome"):
            await cdp_command("ws://example.org/cdp", "Browser.close")
