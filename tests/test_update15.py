import asyncio
import unittest
from unittest.mock import AsyncMock,MagicMock,patch
from types import SimpleNamespace
from chatgpt_web2api.dynamic_pool import DynamicPool,RecycleQuarantined
from chatgpt_web2api.rest_owned_pool import OwnedDriverBrowser
from test_update14 import Browser

class QuarantineBrowser(Browser):
    def __init__(self):
        super().__init__()
        self.quarantine=set()
        self.blocked=True
    async def recycle(self,s,session):
        if s in self.quarantine:
            raise RecycleQuarantined("fixture hydration")
        await super().recycle(s,session)
    async def recover_quarantined(self,s):
        if self.blocked:
            raise RecycleQuarantined("fixture hydration")
        self.resets+=1

class RecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.b=QuarantineBrowser()
        self.protected=set()
        self.p=DynamicPool(self.b,capacity=4,warm_spares=2,burst_reserve=2,recycle_idle=True,
            eager_replenish=True,affinity_grace=.001,poll=.002,protected_sessions=lambda:self.protected)
        self.p.quarantine_delay=.02
        await self.p.start()
        await self.until(lambda:len(self.p.spares)==4)
    async def asyncTearDown(self):
        await self.p.close()
    async def until(self,pred):
        async with asyncio.timeout(2):
            while not pred():await asyncio.sleep(.003)
    async def test_quarantine_cannot_be_leased_and_recovers_same_target(self):
        self.protected.add("a")
        async with self.p.lease(session="a") as (s,_): pass
        self.b.quarantine.add(s)
        self.protected.clear()
        await self.until(lambda:s in self.p.quarantined)
        self.assertIn(s,self.b.tabs)
        self.assertNotIn(s,self.p.spares)
        self.assertEqual(self.b.dropped,0)
        self.b.blocked=False
        await self.until(lambda:s in self.p.spares)
        self.assertEqual(self.b.created,4)
        self.assertEqual(self.b.dropped,0)
        self.assertNotIn(s,self.p.owners)
    async def test_exhausted_quarantine_is_not_evicted_or_released(self):
        self.protected.add("a")
        async with self.p.lease(session="a") as (s,_):pass
        self.b.quarantine.add(s);self.protected.clear()
        await self.until(lambda:self.p.quarantine_attempts.get(s)==4)
        with self.assertRaises(TimeoutError):await self.p.acquire("a",.03)
        self.assertEqual(self.b.dropped,0)
        self.assertNotIn(s,self.p.spares)

class NavigationTests(unittest.IsolatedAsyncioTestCase):
    async def test_direct_reset_preserves_strict_blank_verification(self):
        b=SimpleNamespace(recycle_full_navigation=0,warm_blank_verified=0,recycle_safe_expression=lambda:"safe")
        d=MagicMock()
        d._js_strict=AsyncMock(return_value=True)
        d.navigate_new_chat=AsyncMock()
        lease=SimpleNamespace(assert_identity=MagicMock(),verify=AsyncMock())
        blank={"blank":True,"draft":None}
        with patch("chatgpt_web2api.draft_recovery.inspect_fresh_or_draft",AsyncMock(side_effect=[{"blank":False,"draft":None},blank,blank])):
            await OwnedDriverBrowser._warm_blank(b,d,lease,allow_navigation=True)
        d.navigate_new_chat.assert_awaited_once_with(force_full=True,maintenance=True)
        self.assertEqual(b.warm_blank_verified,1)
    async def test_unsafe_content_is_never_navigated(self):
        b=SimpleNamespace(recycle_safe_expression=lambda:"safe")
        d=MagicMock();d._js_strict=AsyncMock(return_value=False);d.navigate_new_chat=AsyncMock()
        with patch("chatgpt_web2api.draft_recovery.inspect_fresh_or_draft",AsyncMock(return_value={"blank":False,"draft":None})):
            with self.assertRaises(RecycleQuarantined):
                await OwnedDriverBrowser._warm_blank(b,d,SimpleNamespace(assert_identity=MagicMock()),allow_navigation=True)
        d.navigate_new_chat.assert_not_awaited()
    async def test_old_turn_not_accepted_as_blank(self):
        b=SimpleNamespace(recycle_full_navigation=0,warm_blank_verified=0,recycle_safe_expression=lambda:"safe")
        d=MagicMock();d._js_strict=AsyncMock(return_value=True);d.navigate_new_chat=AsyncMock()
        lease=SimpleNamespace(assert_identity=MagicMock(),verify=AsyncMock())
        with patch("chatgpt_web2api.draft_recovery.inspect_fresh_or_draft",AsyncMock(return_value={"blank":False,"draft":None})):
            from chatgpt_web2api.model_modes import ModeUnavailable
            with self.assertRaises(ModeUnavailable):
                await OwnedDriverBrowser._warm_blank(b,d,lease,allow_navigation=True)
        self.assertEqual(b.warm_blank_verified,0)



class PreloadPressureTests(unittest.IsolatedAsyncioTestCase):
    async def test_transient_pressure_waits_then_admits(self):
        import time
        from collections import Counter
        from chatgpt_web2api.rest_owned_pool import RestOwnedPool
        values=iter([.84,.7])
        pool=SimpleNamespace(guard_response=lambda:None,pressure_ratio=lambda:next(values),pool=SimpleNamespace(lifecycle_counts=Counter()),error=MagicMock())
        result=await RestOwnedPool._wait_preload_pressure(pool,time.monotonic()+1)
        self.assertIsNone(result)
        self.assertEqual(pool.pool.lifecycle_counts["preload_pressure_waited"],1)
        pool.error.assert_not_called()
    async def test_pressure_deadline_is_not_extended(self):
        import time
        from collections import Counter
        from chatgpt_web2api.rest_owned_pool import RestOwnedPool
        pool=SimpleNamespace(guard_response=lambda:None,pressure_ratio=lambda:.85,pool=SimpleNamespace(lifecycle_counts=Counter()),error=MagicMock(return_value="rejected"))
        start=time.monotonic()
        result=await RestOwnedPool._wait_preload_pressure(pool,start+.02)
        self.assertEqual(result,"rejected")
        self.assertLess(time.monotonic()-start,.5)
        self.assertEqual(pool.pool.lifecycle_counts["preload_pressure_timeout"],1)
