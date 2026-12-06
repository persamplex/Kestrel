import asyncio
import time
import unittest
from unittest.mock import AsyncMock,MagicMock,patch
from chatgpt_web2api.dynamic_pool import DynamicPool
from chatgpt_web2api.rest_owned_pool import BackgroundLease
from chatgpt_web2api.chatgpt_dom import ChatGPTDom
from chatgpt_web2api.dom_wait import observer_expression
from test_update14 import Browser

class PolicyTests(unittest.IsolatedAsyncioTestCase):
    def make(self):
        self.b=Browser();self.ram=.60;self.cpu=.20;self.submitting=False
        self.p=DynamicPool(self.b,capacity=4,warm_spares=2,burst_reserve=2,recycle_idle=True,
            adaptive=True,maintenance_stagger=.005,eager_replenish=True,poll=.005,
            memory_ratio=lambda:self.ram,cpu_ratio=lambda:self.cpu,submission_busy=lambda:self.submitting,
            evict_idle_under_pressure=True,affinity_grace=.001)
        return self.p
    async def test_budget_and_priority(self):
        p=self.make();p.spares=[1,2];p.leased={3};self.submitting=True;p._pressure()
        self.assertEqual(p.maintenance_budget(),0)
        self.submitting=False;self.cpu=.85
        self.assertEqual(p.maintenance_budget(),0)
        p.spares=[];p.waiters={"a":1,"b":1}
        self.assertEqual(p.maintenance_budget(),2)
        self.ram=.83;p._pressure();self.assertEqual(p.maintenance_budget(),1)
        self.ram=.92;p._pressure();self.assertEqual(p.maintenance_budget(),0)
    async def test_short_memory_spike_preserves_ready_tabs(self):
        p=self.make();await p.start()
        try:
            async with asyncio.timeout(2):
                while len(p.spares)<4:await asyncio.sleep(.01)
            self.ram=.91;await asyncio.sleep(.06)
            self.assertEqual(len(p.spares),4);self.assertEqual(self.b.dropped,0)
            self.ram=.65;await asyncio.sleep(.03)
            self.assertFalse(p.pressure)
        finally:await p.close()
    async def test_persistent_deficit_and_recent_timeout_report_degraded(self):
        p=self.make();p.deficit_since=time.monotonic()-21
        self.assertTrue(p.capacity_degraded())
        p.deficit_since=None;p.last_acquire_timeout=time.monotonic()
        self.assertTrue(p.capacity_degraded())
        p.last_acquire_timeout=time.monotonic()-61
        self.assertFalse(p.capacity_degraded())
    async def test_pressure_release_wakes_waiter(self):
        p=self.make();await p.start()
        try:
            async with asyncio.timeout(2):
                while len(p.spares)<4:await asyncio.sleep(.01)
            self.ram=.92
            task=asyncio.create_task(p.acquire("wait",.5))
            await asyncio.sleep(.04);self.assertFalse(task.done())
            self.ram=.65
            slot=await task
            self.assertIn(slot,p.leased)
            p.leased.remove(slot);p.last_used[slot]=p.clock()
        finally:await p.close()
    def test_coalesced_observer_preserves_predicate_and_cleanup(self):
        s=observer_expression("()=>document.body!==null",1000,coalesce=True)
        self.assertIn("document.body!==null",s);self.assertIn("clearTimeout(scheduled)",s)
        self.assertIn("scheduled=setTimeout",s);self.assertIn("observer?.disconnect()",s)
    def test_container_profile_is_not_per_tab_attribution(self):
        p=self.make();self.b.tabs[1]=(1,object())
        p.profile_resources=lambda:{"ram_bytes":200,"cpu_usage_usec":300}
        p.profile_phase("lease",1,time.monotonic(),{"ram_bytes":100,"cpu_usage_usec":200})
        self.assertEqual(p.slot_profiles[1]["lease"]["container_ram_delta_bytes"],100)
        self.assertEqual(p.slot_profiles[1]["lease"]["container_cpu_delta_usec"],100)

class SendTests(unittest.IsolatedAsyncioTestCase):
    def driver(self):
        d=MagicMock()
        lease=MagicMock(spec=BackgroundLease)
        lease.verify=AsyncMock()
        d._foreground_lease=lease
        d._js_with_data_strict=AsyncMock()
        d._cdp=AsyncMock()
        return d,lease
    async def test_verified_fast_activation_has_one_call(self):
        d,l=self.driver()
        with patch.dict("os.environ",{"W2A_DOM_FUNCTION_SEND":"1"}),patch("chatgpt_web2api.dom_function_submit.activate_if_supported",AsyncMock(return_value=True)) as send:
            await ChatGPTDom(d).click_send()
        send.assert_awaited_once();l.assert_identity.assert_called_once();d._js_with_data_strict.assert_not_awaited();d._cdp.assert_not_awaited()
    async def test_uncertain_activation_never_replayed(self):
        from chatgpt_web2api.cdp_driver import SendReadinessError
        d,l=self.driver()
        with patch.dict("os.environ",{"W2A_DOM_FUNCTION_SEND":"1"}),patch("chatgpt_web2api.dom_function_submit.activate_if_supported",AsyncMock(side_effect=SendReadinessError("uncertain"))) as send:
            with self.assertRaises(SendReadinessError):await ChatGPTDom(d).click_send()
        send.assert_awaited_once();d._js_with_data_strict.assert_not_awaited()
    async def test_proven_unsupported_rechecks_guard_before_retry(self):
        d,l=self.driver()
        d._js_with_data_strict.return_value='{"status":"ready","x":5,"y":5}'
        with patch.dict("os.environ",{"W2A_DOM_FUNCTION_SEND":"1"}),patch("chatgpt_web2api.dom_function_submit.activate_if_supported",AsyncMock(side_effect=[False,True])) as send:
            await ChatGPTDom(d).click_send()
        self.assertEqual(send.await_count,2);l.verify.assert_awaited_once();d._cdp.assert_not_awaited()
