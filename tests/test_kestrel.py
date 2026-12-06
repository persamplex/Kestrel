import asyncio
import unittest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from chatgpt_web2api.kestrel import Runtime, queue_slot, QueueDeadline, mark, count_cdp


class TestKestrel(unittest.IsolatedAsyncioTestCase):
    async def test_admission_metrics_and_auth(self):
        def auth(req):
            return None if req.headers.get("Authorization") == "Bearer fixture" else web.Response(status=401)
        rt = Runtime(auth)
        rt.limit = 1
        app = web.Application(middlewares=[rt.middleware])
        app.on_response_prepare.append(rt.headers)
        entered, release = asyncio.Event(), asyncio.Event()
        async def handler(req):
            mark("queue_enter")
            mark("local_lock")
            count_cdp()
            entered.set()
            await release.wait()
            mark("submitted")
            mark("first_content")
            mark("last_content")
            return web.json_response({"answer":"fixture"})
        app.router.add_post("/v1/chat/completions", handler)
        app.router.add_get("/metrics", rt.metrics)
        async with TestClient(TestServer(app)) as c:
            headers = {"Authorization":"Bearer fixture"}
            self.assertEqual((await c.post("/v1/chat/completions")).status,401)
            pending = asyncio.create_task(c.post("/v1/chat/completions",headers=headers))
            await asyncio.wait_for(entered.wait(), 2)
            busy = await c.post("/v1/chat/completions",headers=headers)
            self.assertEqual(busy.status,503)
            self.assertEqual((await busy.json())["error"]["code"],"queue_full")
            release.set()
            r = await pending
            self.assertEqual(r.status,200)
            self.assertTrue(r.headers.get("X-Request-ID"))
            self.assertEqual((await c.get("/metrics")).status,401)
            m = await (await c.get("/metrics",headers=headers)).json()
            self.assertEqual(m["rejected"],1)
            self.assertEqual(m["inflight"],0)
            self.assertEqual(m["success_latency"]["cdp_calls"]["p50"],1)
            self.assertIn("request_to_send_ms",m["success_latency"])
            self.assertIn("send_to_first_content_ms",m["success_latency"])
            self.assertGreaterEqual(m["success_latency"]["request_to_send_ms"]["p50"],0)
            self.assertEqual(m["statuses"],{"200":1,"queue_full":1})
            self.assertEqual(m["runtime_update"],15)
            self.assertEqual(len(m["recent_requests"]),1)
            row=m["recent_requests"][0]
            self.assertEqual(row["request_id"],r.headers["X-Request-ID"])
            self.assertIn("request_to_send_ms",row)
            self.assertNotIn("prompt",row)
            self.assertNotIn("cdp_timings",row)

    async def test_queue_timeout_no_leaked_lock(self):
        lock = asyncio.Lock()
        await lock.acquire()
        with self.assertRaises(QueueDeadline):
            async with queue_slot(lock,.01):
                self.fail("unexpected admission")
        self.assertTrue(lock.locked())
        lock.release()
        async with queue_slot(lock,.1):
            self.assertTrue(lock.locked())
        self.assertFalse(lock.locked())

    async def test_queue_cancel(self):
        lock=asyncio.Lock()
        await lock.acquire()
        async def waiter():
            async with queue_slot(lock,5):
                self.fail("unexpected admission")
        t=asyncio.create_task(waiter())
        await asyncio.sleep(.01)
        t.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await t
        self.assertTrue(lock.locked())
        lock.release()
        self.assertFalse(lock.locked())

    async def test_stream_error_not_success(self):
        rt=Runtime(lambda r:None)
        app=web.Application(middlewares=[rt.middleware])
        app.on_response_prepare.append(rt.headers)
        async def handler(req):
            r=web.StreamResponse()
            await r.prepare(req)
            await r.write(b"fixture")
            r["send_failed"]=True
            await r.write_eof()
            return r
        app.router.add_post("/v1/chat/completions",handler)
        async with TestClient(TestServer(app)) as c:
            r=await c.post("/v1/chat/completions")
            self.assertTrue(r.headers.get("X-Request-ID"))
            await r.read()
            self.assertEqual(rt.status["stream_error"],1)

