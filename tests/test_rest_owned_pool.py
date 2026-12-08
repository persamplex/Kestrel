import asyncio
import unittest
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp.test_utils import TestClient, TestServer

from chatgpt_web2api.api_server import APIServer
from chatgpt_web2api.breakers import BreakerRegistry
from chatgpt_web2api.cdp_driver import AuthExpiredError, RateLimitError, StreamChunk
from chatgpt_web2api.config import Config
from chatgpt_web2api.rest_owned_pool import AccountGuard, RestOwnedPool, ForegroundGate
from chatgpt_web2api.dynamic_pool import DynamicPool
from labs.owned_async.test_dynamic import FakeBrowser

CID = "12345678-1234-1234-1234-123456789abc"
FLAGS = {"origin": True, "signed_in": True, "composer": True, "challenge": False, "login": False}


class FixtureDriver:
    def __init__(self, lab, number, **kwargs):
        self.lab = lab
        self.target_id = f"fixture-{number}"
        self.has_owned_target = True
        self.is_connected = False
        self._current_conv_id = None
        self.port = kwargs["cdp_port"]
        self.tab_mode = "owned"
        self._guard = kwargs["submission_guard"]
        self._prepare = kwargs["owned_ui_prepare"]
        self._ready = FLAGS.copy()
        self._safe_preload = True
        self._foreground_lease = None
        self._activation_fails = False

    async def connect(self):
        self.is_connected = True
        self.lab.live.add(self.target_id)
        await self._prepare(self)

    async def close(self):
        self.is_connected = False
        self.lab.live.discard(self.target_id)

    async def _cdp(self, method, params, **kwargs):
        if method == "Page.bringToFront":
            if self._activation_fails:
                return {"error":{"message":"fixture refused focus"}}
            self.lab.focused = self.target_id
            return {}
        raise AssertionError(method)

    async def _js_strict(self, script, **kwargs):
        if script.startswith("(()=>{const flags="):
            return {**self._ready, "focused": self.lab.focused == self.target_id}
        if script.startswith("(()=>{const flags="):
            return {**self._ready, "focused": self.lab.focused == self.target_id}
        if ForegroundGate.FOCUSED in script:
            return self.lab.focused == self.target_id
        if script == "location.href":
            return f"https://chatgpt.com/c/{self._current_conv_id}"
        if script == RestOwnedPool.safe_preload_expression():
            return self._safe_preload
        return self._ready.copy()

    def _is_url_at_conversation(self, url, cid):
        return url == f"https://chatgpt.com/c/{cid}"

    async def navigate_new_chat(self, **kwargs):
        self._current_conv_id = None

    async def navigate_conversation(self, cid):
        self._current_conv_id = cid

    async def send_and_stream(self, text, **kwargs):
        await self._guard(self)
        from chatgpt_web2api.kestrel import mark
        mark("send_attempt")
        mark("submitted")
        self.lab.calls.append((self.target_id, self._current_conv_id, text))
        if self._foreground_lease is not None:
            await self._foreground_lease.verify()
            self.lab.ui_order.append(self.target_id)
            self._foreground_lease.release()
        self.lab.active += 1
        self.lab.peak = max(self.lab.active, self.lab.peak)
        try:
            if "limit" in text:
                raise RateLimitError(retry_after=17)
            if self.lab.gate is not None:
                await self.lab.gate.wait()
            if self._current_conv_id is None and kwargs.get("model"):
                self._current_conv_id = str(uuid.uuid4())
            yield StreamChunk(delta=text)
            yield StreamChunk(delta="", finish_reason="stop")
        finally:
            self.lab.active -= 1


class OwnedPoolTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.live = set()
        self.calls = []
        self.focused = None
        self.ui_order = []
        self.drivers = []
        self.active = self.peak = 0
        self.gate = None
        cfg = Config()
        cfg.server.api_keys = ["fixture-key"]
        cfg.server.require_api_key = True
        self.anchor = MagicMock()
        self.anchor.target_id = "sign-in-anchor"
        self.anchor.is_connected = True

        async def targets(*args, **kwargs):
            return {"result":{"targetInfos":[{"targetId":t} for t in self.live]}}

        self.anchor._browser_cdp = AsyncMock(side_effect=targets)
        self.anchor._js_strict = AsyncMock(return_value=FLAGS.copy())

        def factory(**kwargs):
            d = FixtureDriver(self, len(self.drivers), **kwargs)
            self.drivers.append(d)
            return d

        patches = [
            patch.dict("os.environ", {"KESTREL_ASYNC_DRIVER_QUEUE":"pool","W2A_WARM_SHADOW":"0","KESTREL_UI_EXECUTION_MODE":"foreground","KESTREL_JSON_BRIDGE":"0","KESTREL_WORKER_IDLE_TTL":"300","KESTREL_LOG_REQUEST_BODY":"0","KESTREL_LOG_RESPONSE_BODY":"0"}),
            patch("chatgpt_web2api.rest_owned_pool.CDPDriver", side_effect=factory),
            # This fixture tests request dispatch, not the live warmup prompt.
            # Its fake browser has already verified readiness in connect().
            patch("chatgpt_web2api.rest_owned_pool.OwnedDriverBrowser.prepare",new=AsyncMock()),
            patch("chatgpt_web2api.rest_owned_pool.cpu_budget", return_value=1.5),
            patch("chatgpt_web2api.rest_owned_pool.memory_budget", return_value=1280*1024*1024),
            patch("chatgpt_web2api.rest_owned_pool.resources", return_value={"ram_bytes":100,"ram_limit_bytes":1000}),
            patch("chatgpt_web2api.api_server.MutationLock", return_value=MagicMock()),
            patch("chatgpt_web2api.model_modes.UI"),
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)
        from chatgpt_web2api.model_modes import UI
        UI.return_value.set_effort = AsyncMock()
        UI.return_value.unpersonalized = AsyncMock()
        self.api = APIServer(cfg, self.anchor)
        self.api._async_queue.pool.prepare_delay = 0
        self.client = TestClient(TestServer(self.api.app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        await self.api._async_queue.pool.wait_ready(2)

    def post(self, text, cid=None, stream=False):
        body = {"model":"GPT-6.2-instant","messages":[{"role":"user","content":text}],"stream":stream}
        if cid is not None:
            body["conversation_id"] = cid
        return self.client.post("/v1/chat/completions",json=body,headers={"Authorization":"Bearer fixture-key"})

    async def wait_calls(self, count):
        async with asyncio.timeout(3):
            while len(self.calls) < count:
                await asyncio.sleep(.005)

    async def test_independent_requests_parallel_and_metrics(self):
        self.gate = asyncio.Event()
        a = asyncio.create_task(self.post("one"))
        b = asyncio.create_task(self.post("two"))
        try:
            await self.wait_calls(2)
            self.assertEqual(self.peak, 2)
            self.assertEqual(len({x[0] for x in self.calls}), 2)
        finally:
            self.gate.set()
            ra, rb = await asyncio.gather(a,b)
        self.assertEqual((ra.status,rb.status),(200,200))
        self.assertIn("one",(await ra.json())["choices"][0]["message"]["content"])
        self.assertIn("two",(await rb.json())["choices"][0]["message"]["content"])
        metrics = await (await self.client.get("/metrics",headers={"Authorization":"Bearer fixture-key"})).json()
        self.assertEqual(metrics["execution_mode"],"async-owned-tab-pool")
        self.assertEqual(metrics["browser_workers_per_process"],2)
        self.assertEqual(metrics["dispatcher"]["peak_leased_tabs"],2)
        self.assertNotIn("sign-in-anchor",self.live)
        self.assertEqual(len(set(self.ui_order)),2)
        self.assertEqual(metrics["dispatcher"]["foreground_activations"],2)
        self.assertFalse(self.api._async_queue.browser.foreground.lock.locked())

    async def test_same_new_request_wait_is_distinct_from_pool_wait(self):
        self.gate=asyncio.Event()
        a=asyncio.create_task(self.post("same fixture question"))
        try:
            await self.wait_calls(1)
            b=asyncio.create_task(self.post("same fixture question"))
            async with asyncio.timeout(2):
                while self.api._async_queue.engine.status()["blocked_session_jobs"]!=1:
                    await asyncio.sleep(.005)
            self.assertEqual(self.peak,1)
            self.assertEqual(len(self.calls),1)
            self.assertEqual(self.api._async_queue.status()["eligible_session_count"],0)
        finally:
            self.gate.set()
        try:
            ra,rb=await asyncio.gather(a,b)
            self.assertEqual((ra.status,rb.status),(200,200))
            self.assertEqual(self.peak,1)
            m=await (await self.client.get("/metrics",headers={"Authorization":"Bearer fixture-key"})).json()
            for field in ("dispatcher_wait_ms","pool_acquire_ms","post_pool_queue_ms"):
                self.assertIn(field,m["success_latency"])
            self.assertEqual(m["dispatcher"]["blocked_session_jobs"],0)
            self.assertEqual(m["dispatcher"]["pool_waiting_requests"],0)
        finally:
            await asyncio.gather(a,b,return_exceptions=True)

    async def test_same_content_independent_known_conversations_fixture(self):
        other=str(uuid.uuid4())
        self.gate=asyncio.Event()
        a=asyncio.create_task(self.post("same fixture question",CID))
        b=asyncio.create_task(self.post("same fixture question",other))
        try:
            await self.wait_calls(2)
            self.assertEqual(self.peak,2)
            self.assertEqual(len({x[0] for x in self.calls}),2)
            self.assertEqual(self.api._async_queue.status()["leased_tabs"],2)
        finally:
            self.gate.set()
            ra,rb=await asyncio.gather(a,b)
        self.assertEqual((ra.status,rb.status),(200,200))
        self.assertEqual((await ra.json())["conversation_id"],CID)
        self.assertEqual((await rb.json())["conversation_id"],other)

    async def test_foreground_reuses_verified_actual_focus(self):
        d=self.drivers[0]
        self.focused=d.target_id
        d._activation_fails=True
        gate=self.api._async_queue.browser.foreground
        async with gate.scope(d) as lease:
            await lease.verify()
            self.assertEqual(gate.focus_reuses,1)
        self.assertFalse(gate.lock.locked())
        self.assertEqual(gate.failures,0)

    async def test_foreground_failure_releases_lock_without_send(self):
        for d in self.drivers:
            d._activation_fails=True
        r=await self.post("blocked")
        self.assertEqual(r.status,503)
        self.assertEqual((await r.json())["error"]["code"],"foreground_unavailable")
        self.assertEqual(self.calls,[])
        gate=self.api._async_queue.browser.foreground
        self.assertFalse(gate.lock.locked())
        self.assertEqual(gate.failures,1)

    async def test_model_failure_releases_lock_and_other_chat_succeeds(self):
        from chatgpt_web2api.model_modes import UI, ModelPickerUnavailable
        UI.return_value.set_effort.side_effect=[ModelPickerUnavailable("fixture model menu"),None]
        a,b=await asyncio.gather(self.post("one"),self.post("two"))
        self.assertEqual(sorted([a.status,b.status]),[200,503])
        error=await (a if a.status==503 else b).json()
        self.assertEqual(error["error"]["code"],"model_picker_unavailable")
        self.assertFalse(error["error"]["message_submitted"])
        self.assertEqual(len(self.calls),1)
        self.assertFalse(self.api._async_queue.browser.foreground.lock.locked())

    async def test_preload_two_conversations_reuses_tabs_without_sending(self):
        headers={"Authorization":"Bearer fixture-key"}
        other=str(uuid.uuid4())
        async def prepare(cid):
            return await self.client.post("/v1/conversations/prepare",json={"conversation_id":cid},headers=headers)
        a,b=await asyncio.gather(prepare(CID),prepare(other))
        self.assertEqual((a.status,b.status),(200,200))
        self.assertFalse((await a.json())["message_submitted"])
        self.assertEqual(self.calls,[])
        before={d._current_conv_id:d.target_id for d in self.drivers}
        r=await prepare(CID)
        self.assertTrue((await r.json())["reused"])
        x,y=await asyncio.gather(self.post("same question",CID),self.post("same question",other))
        self.assertEqual((x.status,y.status),(200,200))
        self.assertEqual({cid:target for target,cid,_ in self.calls},before)
        self.assertEqual(len(self.drivers),2)
        m=self.api._async_queue.status()
        self.assertEqual(m["prepared_conversations"],3)
        self.assertEqual(m["prepare_reuses"],1)
        self.assertEqual(m["idle_ttl_seconds"],300)

    async def test_preload_auth_schema_and_draft_guards(self):
        route="/v1/conversations/prepare"
        r=await self.client.post(route,json={"conversation_id":CID})
        self.assertEqual(r.status,401)
        headers={"Authorization":"Bearer fixture-key"}
        for body in ({"conversation_id":"https://example.com"}, {"conversation_id":CID,"messages":[]}, {}):
            r=await self.client.post(route,json=body,headers=headers)
            self.assertEqual(r.status,400)
        for d in self.drivers:d._safe_preload=False
        r=await self.client.post(route,json={"conversation_id":CID},headers=headers)
        self.assertEqual(r.status,409)
        self.assertEqual(self.calls,[])
        self.assertTrue(all(d._current_conv_id is None for d in self.drivers))

    async def test_new_conversation_rebind_preserves_both_tabs(self):
        r1,r2 = await asyncio.gather(self.post("first-a"),self.post("first-b"))
        a,b = (await r1.json())["conversation_id"],(await r2.json())["conversation_id"]
        self.assertNotEqual(a,b)
        first = {cid: driver.target_id for cid in (a,b) for driver in self.drivers
                 if driver._current_conv_id == cid}
        created = len(self.drivers)
        r3,r4 = await asyncio.gather(self.post("second-a",a),self.post("second-b",b))
        self.assertEqual((r3.status,r4.status),(200,200))
        second = {cid:target for target,cid,_ in self.calls[-2:]}
        self.assertEqual(first[a],second[a])
        self.assertEqual(first[b],second[b])
        self.assertEqual(len(self.drivers),created)
        status=self.api._async_queue.status()
        self.assertEqual(status["affinity_bindings"],2)
        self.assertEqual(status["affinity_reuses"],2)
        self.assertEqual(status["affinity_failures"],0)

    async def test_same_conversation_serial(self):
        self.gate = asyncio.Event()
        a = asyncio.create_task(self.post("first",CID))
        await self.wait_calls(1)
        b = asyncio.create_task(self.post("second",CID))
        try:
            await asyncio.sleep(.07)
            self.assertEqual(len(self.calls),1)
            self.assertEqual(self.peak,1)
        finally:
            self.gate.set()
            ra,rb = await asyncio.gather(a,b)
        self.assertEqual((ra.status,rb.status),(200,200))
        self.assertEqual(self.calls[0][0],self.calls[1][0])

    async def test_rate_limit_blocks_account_and_never_replays(self):
        pool=self.api._async_queue
        self.assertEqual(pool.pool_acquire_seconds,min(30,pool.runtime.queue_seconds))
        r = await self.post("limit")
        self.assertEqual(r.status,429)
        self.assertGreaterEqual(int(r.headers["Retry-After"]),1)
        r2 = await self.post("independent")
        self.assertEqual(r2.status,429)
        self.assertEqual(len(self.calls),1)

    async def test_sse_response_trace(self):
        r = await self.post("stream text",stream=True)
        self.assertEqual(r.status,200)
        self.assertTrue(r.headers.get("X-Request-ID"))
        self.assertIn(b"stream text",await r.read())

    async def test_new_sessions_do_not_wait_full_idle_ttl(self):
        for text in ("one","two","three","four"):
            r = await self.post(text)
            self.assertEqual(r.status,200)
        self.assertLessEqual(len(self.live),2)
        self.assertEqual(len(self.calls),4)

    async def test_unverified_auth_blocks_before_send(self):
        spare=self.api._async_queue.pool.spare
        self.api._async_queue.browser.tabs[spare][0]._ready["challenge"]=True
        r=await self.post("blocked")
        self.assertEqual(r.status,503)
        self.assertEqual((await r.json())["error"]["code"],"cloudflare_challenge")
        self.assertEqual(len(self.calls),0)
        self.assertTrue(self.api._async_queue.guard.auth_blocked)


class GuardTests(unittest.IsolatedAsyncioTestCase):
    async def test_guard_does_not_retry_challenge(self):
        g=AccountGuard(BreakerRegistry())
        d=MagicMock()
        d._js_strict=AsyncMock(return_value={**FLAGS,"challenge":True})
        with self.assertRaises(AuthExpiredError):
            await g.verify_browser(d)
        with self.assertRaises(AuthExpiredError):
            await g.verify_browser(d)
        d._js_strict.assert_awaited_once()

    async def test_pending_home_hydrates_without_auth_trip(self):
        g=AccountGuard(BreakerRegistry())
        d=MagicMock()
        pending={**FLAGS,"signed_in":False,"composer":False}
        d._js_strict=AsyncMock(side_effect=[pending,pending,FLAGS.copy()])
        await g.prepare_browser(d,timeout=.2,poll=.001)
        self.assertEqual(d._js_strict.await_count,3)
        self.assertFalse(g.auth_blocked)

    async def test_missing_composer_is_not_auth_failure(self):
        from chatgpt_web2api.model_modes import ModeUnavailable
        g=AccountGuard(BreakerRegistry())
        d=MagicMock()
        d._js_strict=AsyncMock(return_value={**FLAGS,"composer":False})
        with self.assertRaises(ModeUnavailable):
            await g.prepare_browser(d,timeout=.015,poll=.001)
        self.assertFalse(g.auth_blocked)

    async def test_challenge_interrupts_readiness(self):
        g=AccountGuard(BreakerRegistry())
        d=MagicMock()
        d._js_strict=AsyncMock(side_effect=[{**FLAGS,"composer":False},{**FLAGS,"challenge":True},FLAGS.copy()])
        with self.assertRaises(AuthExpiredError):
            await g.prepare_browser(d,timeout=.2,poll=.001)
        self.assertEqual(d._js_strict.await_count,2)

    async def test_rebind_rejects_duplicate_and_unleased_owners(self):
        b=FakeBrowser()
        p=DynamicPool(b,capacity=2,warm_spares=2,poll=.005)
        try:
            async with p.lease(session="a",timeout=2) as (a,_):
                async with p.lease(session="b",timeout=2) as (b_slot,_):
                    self.assertFalse(await p.rebind(a,"a","b"))
                    self.assertFalse(await p.rebind(a,"wrong","c"))
                    self.assertTrue(await p.rebind(a,"a","c"))
                    self.assertEqual(p.owners[a],"c")
                self.assertFalse(await p.rebind(b_slot,"b","d"))
        finally:
            await p.close()

    async def test_pressure_can_reclaim_idle_owner_but_not_lease(self):
        b=FakeBrowser()
        ratio=[.2]
        p=DynamicPool(b,capacity=2,warm_spares=2,poll=.005,
                      memory_ratio=lambda:ratio[0],evict_idle_under_pressure=True)
        try:
            async with p.lease(session="a",timeout=2) as (a,_):
                pass
            async with p.lease(session="b",timeout=2) as (b_slot,_):
                ratio[0]=.9
                async with asyncio.timeout(1):
                    while a in b.tabs:
                        await asyncio.sleep(.005)
                self.assertIn(b_slot,b.tabs)
                self.assertEqual(p.owners[b_slot],"b")
        finally:
            await p.close()

    async def test_idle_eviction_opt_in(self):
        b=FakeBrowser()
        p=DynamicPool(b,capacity=2,warm_spares=1,poll=.005,evict_idle_on_demand=True)
        try:
            for session in ("a","b","c","d"):
                async with p.lease(session=session,timeout=2):
                    self.assertLessEqual(len(b.tabs),2)
            self.assertGreaterEqual(p.evictions,2)
        finally:
            await p.close()

    def test_pool_requires_single_authenticated_principal(self):
        cfg=Config()
        with patch.dict("os.environ",{"KESTREL_ASYNC_DRIVER_QUEUE":"pool"}):
            with self.assertRaises(ValueError):
                APIServer(cfg,MagicMock())
