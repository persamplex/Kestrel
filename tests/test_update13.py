import asyncio
import json
import unittest
from unittest.mock import AsyncMock, patch
from chatgpt_web2api.dynamic_pool import DynamicPool, TransientPrepareFailure
from chatgpt_web2api.completion_detector import CompletionDetector, DetectorBudgets
from chatgpt_web2api.api_contract import validate_chat

class Browser:
    def __init__(self):
        self.tabs={}
        self.fail_prepare=0
        self.fail_cleanup=False
        self.fail_check=set()
    async def create(self,s):
        self.tabs[s]=(s,object())
    async def prepare(self,s):
        if self.fail_prepare:
            self.fail_prepare-=1
            raise TransientPrepareFailure("fixture")
    async def drop(self,s):
        if self.fail_cleanup:
            raise RuntimeError("fixture cleanup")
        self.tabs.pop(s,None)
    async def check_spare(self,s):
        if s in self.fail_check:
            raise RuntimeError("fixture disconnected")

class PoolTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.b=Browser()
        self.p=DynamicPool(self.b,capacity=4,warm_spares=2,prepare_delay=.01,
            poll=.005,create_timeout=.5,drop_timeout=.5,eager_replenish=True,
            replenish_idle=True,fail_on_prepare=True,probe_interval=999)
        await self.p.wait_ready(1)
    async def asyncTearDown(self):
        await self.p.close()
    async def until(self,pred):
        async with asyncio.timeout(1):
            while not pred(): await asyncio.sleep(.005)
    async def test_replenish_while_both_generating(self):
        async with self.p.lease(session="a") as (a,_):
            async with self.p.lease(session="b") as (b,_):
                await self.until(lambda:len(self.p.spares)==2)
                self.assertEqual(len(self.b.tabs),4)
                self.assertEqual(self.p.leased,{a,b})
                self.assertEqual(self.p.peak_leased,2)
    async def test_warm_failure_drops_known_tab(self):
        self.b.fail_prepare=1
        async with self.p.lease(session="a"):
            await self.until(lambda:self.p.prepare_failures==1 and not self.p.creating)
            self.assertFalse(self.p.closed)
            self.assertEqual(self.p.lifecycle_counts["prepare_recovered"],1)
            self.p.next_prepare_at=0
            await self.until(lambda:len(self.p.spares)==2)
    async def test_spare_health_retires_only_failed_idle(self):
        old=self.p.spares[0]
        self.b.fail_check.add(old)
        self.p.probe_interval=.02
        await self.until(lambda:old not in self.b.tabs and len(self.p.spares)==2)
        self.assertGreaterEqual(self.p.lifecycle_counts["spare_check_failed"],1)
        self.assertFalse(self.p.closed)
    async def test_cleanup_uncertainty_fail_closed(self):
        self.b.fail_cleanup=True
        try:
            with self.assertRaises(RuntimeError):
                async with self.p.lease(session="a"):
                    raise RuntimeError("fixture lease failure")
            self.assertTrue(self.p.closed)
        finally:
            self.b.fail_cleanup=False
    async def test_strict_acquire_deadline(self):
        self.p.memory_ratio=lambda:1
        with self.assertRaises(TimeoutError):
            await self.p.acquire("blocked",.03)
        self.assertEqual(self.p.waiters,{})

class Driver:
    target_id="owned"
    is_connected=True
    def __init__(self,frames):
        self.frames=iter(frames)
        self.fail=False
    async def _cdp(self,method,params,**kw):
        if method=="Target.getTargetInfo":
            return {"result":{"targetInfo":{"targetId":"wrong" if self.fail else self.target_id}}}
        return {"result":{"result":{"value":{"origin":"https://chatgpt.com","challenge":False,"login":False}}}}
    async def _js_strict(self,script,**kw):
        if "t.slice" in script:
            return '{"text":""}'
        return json.dumps(next(self.frames))
class GenerationTests(unittest.IsolatedAsyncioTestCase):
    async def collect(self,driver):
        detector=CompletionDetector(driver)
        with patch("chatgpt_web2api.completion_detector.asyncio.sleep",new=AsyncMock()), patch(
            "chatgpt_web2api.completion_detector.time",monotonic=iter(range(0,100000,1000)).__next__):
            return [x.delta async for x in detector.stream_until_complete(
                initial_count=0,timeout=None,turn_anchor=None,dom_baseline={"keys":["old"],"path":"/"},
                prompt="fixture",budgets=DetectorBudgets(1,1,1))]
    async def test_generation_continues_past_all_old_limits(self):
        frames=[{"key":"new","state":"streaming","text":"","path":"/"}]*4
        frames.append({"key":"new","state":"complete","text":"done","path":"/"})
        self.assertEqual(await self.collect(Driver(frames)),["done"])
    async def test_target_identity_loss_raises(self):
        d=Driver([]);d.fail=True
        with self.assertRaisesRegex(RuntimeError,"identity lost"):
            await self.collect(d)

class ContractTests(unittest.TestCase):
    def setUp(self):
        self.body={"model":"GPT-6.2-instant","messages":[{"role":"user","content":"fixture"}]}
    def test_text_contract(self):
        self.assertIsNone(validate_chat(self.body))
        self.assertIsNone(validate_chat({**self.body,"stream":True,"stream_options":{"include_usage":False}}))
    def test_unsupported_parameters(self):
        for extra in ({"tools":[]},{"temperature":.5},{"n":2},{"response_format":{"type":"json_object"}},
                      {"stream":True,"stream_options":{"include_usage":True}},
                      {"messages":[{"role":"user","content":[{"type":"image_url","image_url":{}}]}]}):
            r=validate_chat({**self.body,**extra})
            self.assertEqual(r.status,400)
            self.assertEqual(json.loads(r.text)["error"]["code"],"unsupported_parameter")


class SupervisorTests(unittest.IsolatedAsyncioTestCase):
    async def test_restart_budget_persists_and_expires(self):
        import tempfile
        from pathlib import Path
        from chatgpt_web2api.pool_supervisor import consume_restart_budget
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)/"budget.json"
            self.assertTrue(consume_restart_budget(p,100))
            self.assertTrue(consume_restart_budget(p,101))
            self.assertFalse(consume_restart_budget(p,102))
            self.assertTrue(consume_restart_budget(p,701))
            p.write_text("invalid")
            self.assertFalse(consume_restart_budget(p,702))
    async def test_restart_waits_for_drain_and_no_auth_or_rate_block(self):
        from types import SimpleNamespace as S
        from chatgpt_web2api.pool_supervisor import restart_permitted
        pool=S(pool=S(closed=True,leased=set(),creating=False),engine=S(active=set(),pending=[]),
            runtime=S(inflight=0),guard=S(auth_blocked=False,remaining=lambda:0),
            outer=S(_breakers=S(first_open=lambda:None)))
        self.assertTrue(restart_permitted(pool))
        pool.pool.leased.add(1)
        self.assertFalse(restart_permitted(pool))
        pool.pool.leased.clear()
        pool.guard.auth_blocked=True
        self.assertFalse(restart_permitted(pool))
        pool.guard.auth_blocked=False
        pool.guard.remaining=lambda:20
        self.assertFalse(restart_permitted(pool))
    async def test_internal_stage_has_named_deadline(self):
        from chatgpt_web2api.stage_deadline import StageDeadline,stage_deadline
        with self.assertRaises(StageDeadline) as caught:
            async with stage_deadline("navigation",.01):
                await asyncio.Event().wait()
        self.assertEqual(caught.exception.stage,"navigation")
    async def test_cdp_send_deadline_no_replay(self):
        from types import SimpleNamespace as S
        from chatgpt_web2api.cdp_transport import CDPTransport
        blocked=asyncio.Event()
        async def send(payload):
            await blocked.wait()
        d=S(_msg_id=0,_pending={},_ws=S(send=AsyncMock(side_effect=send)),reconnect=AsyncMock())
        with self.assertRaises(TimeoutError):
            await CDPTransport(d)._cdp("Runtime.evaluate",{},timeout=.01,_retry=False)
        self.assertEqual(d._pending,{})
        d._ws.send.assert_awaited_once()
        d.reconnect.assert_not_awaited()
    async def test_stream_heartbeat_does_not_cancel_generation(self):
        from chatgpt_web2api.api_server import APIServer
        from types import SimpleNamespace as S
        async def source():
            await asyncio.sleep(.035)
            yield "result"
        resp=S(write=AsyncMock())
        got=[v async for v in APIServer._stream_keepalive(resp,source(),interval=.01)]
        self.assertEqual(got,["result"])
        self.assertGreaterEqual(resp.write.await_count,2)
    async def test_stream_cancel_closes_producer(self):
        from chatgpt_web2api.api_server import APIServer
        from types import SimpleNamespace as S
        closed=asyncio.Event()
        async def source():
            try:
                await asyncio.Event().wait()
                yield "unreachable"
            finally:
                closed.set()
        async def read():
            async for _ in APIServer._stream_keepalive(S(write=AsyncMock()),source(),interval=.01):
                pass
        task=asyncio.create_task(read())
        await asyncio.sleep(.025)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(closed.is_set())


class BurstReserveTests(unittest.IsolatedAsyncioTestCase):
    async def test_unused_capacity_is_prepared_before_burst(self):
        b=Browser()
        p=DynamicPool(b,capacity=4,warm_spares=2,burst_reserve=2,eager_replenish=True,poll=.005)
        await p.start()
        try:
            async with asyncio.timeout(1):
                while len(p.spares)<4: await asyncio.sleep(.005)
            async with p.lease(session="a"):
                async with p.lease(session="b"):
                    self.assertEqual(len(p.spares),2)
                    self.assertEqual(len(b.tabs),4)
        finally:
            await p.close()
