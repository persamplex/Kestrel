import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from chatgpt_web2api.api_server import APIServer
from chatgpt_web2api.config import Config
from chatgpt_web2api.kestrel import mark, count_cdp
from chatgpt_web2api.async_dispatch import Dispatcher


class RestDriverQueueTests(unittest.IsolatedAsyncioTestCase):
    def make_api(self):
        driver = MagicMock()
        driver.navigate_new_chat = AsyncMock()
        with patch.dict("os.environ", {"KESTREL_ASYNC_DRIVER_QUEUE": "1",
                                      "W2A_WARM_SHADOW": "0"}):
            return driver, APIServer(Config(), driver)

    async def test_real_route_fifo_and_trace(self):
        driver, api = self.make_api()
        started, release = asyncio.Event(), asyncio.Event()
        seen = []

        async def response(request, model, text, timeout):
            seen.append(text)
            count_cdp("fixture")
            mark("first_content")
            if len(seen) == 1:
                started.set()
                await release.wait()
            return web.json_response({"answer": text})

        api._full_response = response
        with patch("chatgpt_web2api.api_server.MutationLock", return_value=MagicMock()), patch("chatgpt_web2api.model_modes.UI") as ui:
            ui.return_value.set_effort = AsyncMock()
            async with TestClient(TestServer(api.app)) as client:
                def post(text):
                    return client.post("/v1/chat/completions", json={"model":"GPT-6.2-instant", "messages":[{"role":"user","content":text}]})
                first = asyncio.create_task(post("first"))
                await asyncio.wait_for(started.wait(), 2)
                second = asyncio.create_task(post("second"))
                try:
                    async with asyncio.timeout(2):
                        while not api._async_queue.engine.pending:
                            await asyncio.sleep(.005)
                    self.assertEqual(len(seen), 1)
                finally:
                    release.set()
                    a,b = await asyncio.gather(first,second)
                self.assertEqual((a.status,b.status),(200,200))
                self.assertTrue(a.headers.get("X-Request-ID"))
                self.assertNotEqual(a.headers["X-Request-ID"],b.headers["X-Request-ID"])
                self.assertIn("first",(await a.json())["answer"])
                self.assertIn("second",(await b.json())["answer"])
                metrics = await (await client.get("/metrics")).json()
                self.assertEqual(metrics["execution_mode"],"async-dispatch-serialized")
                self.assertEqual(metrics["dispatcher"]["peak_active_workers"],1)
                self.assertEqual(metrics["cdp_methods_window"],{"fixture":2})
                self.assertEqual(metrics["success_latency"]["queue_ms"]["n"],2)
        self.assertEqual(driver.navigate_new_chat.await_count,2)

    async def test_sse_trace_and_rate_limit_cooldown(self):
        driver, api = self.make_api()

        async def stream(request, *_):
            result = web.StreamResponse(headers={"Content-Type":"text/event-stream"})
            await result.prepare(request)
            await result.write(b"data: fixture\n\n")
            result["send_failed"] = True
            result["rate_limit_retry_after"] = 17
            await result.write_eof()
            return result

        api._stream_response = stream
        with patch("chatgpt_web2api.api_server.MutationLock", return_value=MagicMock()), patch("chatgpt_web2api.model_modes.UI") as ui:
            ui.return_value.set_effort = AsyncMock()
            async with TestClient(TestServer(api.app)) as client:
                body={"model":"GPT-6.2-instant","messages":[{"role":"user","content":"fixture"}],"stream":True}
                result=await client.post("/chat/completions",json=body)
                self.assertEqual(await result.read(),b"data: fixture\n\n")
                self.assertTrue(result.headers.get("X-Request-ID"))
                result=await client.post("/v1/chat/completions",json=body)
                self.assertEqual(result.status,429)
                self.assertGreater(int(result.headers["Retry-After"]),0)
                self.assertEqual(result.headers["x-should-retry"],"false")
        driver.navigate_new_chat.assert_awaited_once()

    async def test_queue_timeout_never_touches_driver(self):
        driver, api = self.make_api()
        api._async_queue.engine.queue_timeout = .05
        started, release = asyncio.Event(), asyncio.Event()
        async def handler(*args):
            started.set()
            await release.wait()
            return web.Response()
        api._full_response = handler
        with patch("chatgpt_web2api.api_server.MutationLock", return_value=MagicMock()), patch("chatgpt_web2api.model_modes.UI") as ui:
            ui.return_value.set_effort = AsyncMock()
            async with TestClient(TestServer(api.app)) as client:
                body={"model":"GPT-6.2-instant","messages":[{"role":"user","content":"fixture"}]}
                first=asyncio.create_task(client.post("/v1/chat/completions",json=body))
                await asyncio.wait_for(started.wait(),2)
                try:
                    second=await client.post("/v1/chat/completions",json=body)
                    self.assertEqual(second.status,503)
                    self.assertEqual((await second.json())["error"]["code"],"queue_timeout")
                finally:
                    release.set()
                    await first
        driver.navigate_new_chat.assert_awaited_once()

    async def test_upstream_timeout_is_not_queue_timeout(self):
        from chatgpt_web2api.async_dispatch import QueueTimeout
        async def operation(job):
            raise TimeoutError("fixture upstream")
        async with Dispatcher(workers=1) as dispatcher:
            with self.assertRaises(TimeoutError) as raised:
                await dispatcher.submit("fixture", operation)
            self.assertNotIsInstance(raised.exception,QueueTimeout)

    async def test_default_is_legacy(self):
        with patch.dict("os.environ",{"KESTREL_ASYNC_DRIVER_QUEUE":"0"}):
            api=APIServer(Config(),MagicMock())
        self.assertIsNone(api._async_queue)
