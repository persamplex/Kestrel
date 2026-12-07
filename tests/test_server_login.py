import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer

from chatgpt_web2api.server_login import cdp_command, novnc_url, session_ready, vnc_password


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


class ContainerLoginTests(unittest.TestCase):
    def test_password_is_created_once_and_stays_private(self):
        with TemporaryDirectory() as directory:
            password_file = Path(directory) / "password"
            first = vnc_password(password_file, persistent=True)
            self.assertRegex(first, r"^[A-Za-z0-9]{8}$")
            self.assertEqual(password_file.stat().st_mode & 0o777, 0o600)
            self.assertEqual(vnc_password(password_file, persistent=True), first)
            self.assertEqual(password_file.read_text(), first + "\n")

    def test_rejects_symlink_or_insecure_password_file(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "password"
            target = Path(directory) / "target"
            target.write_text("unchanged\n")
            path.symlink_to(target)
            with self.assertRaises(OSError):
                vnc_password(path, persistent=True)
            self.assertEqual(target.read_text(), "unchanged\n")
            path.unlink()
            path.write_text("test1234\n")
            path.chmod(0o644)
            with self.assertRaisesRegex(RuntimeError, "0600"):
                vnc_password(path, persistent=True)

    def test_connection_link_uses_public_origin_when_configured(self):
        self.assertEqual(novnc_url(None), "http://127.0.0.1:6080/vnc.html?autoconnect=1")
        self.assertEqual(novnc_url("https://vnc.example"), "https://vnc.example/vnc.html?autoconnect=1")
        with self.assertRaises(ValueError):
            novnc_url("https://user:password@vnc.example")
