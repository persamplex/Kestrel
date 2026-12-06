import asyncio
import time
import unittest
from chatgpt_web2api.dynamic_pool import DynamicPool, RecycleDeferred

class Browser:
    def __init__(self):
        self.tabs={}
        self.created=0
        self.dropped=0
        self.resets=0
        self.reset_active=set()
        self.peak_reset=0
        self.defer=set()
        self.fail=set()
        self.active=set()
    async def create(self,s):
        await asyncio.sleep(.18)
        self.created+=1
        self.tabs[s]=(s,object())
    async def prepare(self,s):
        await asyncio.sleep(.01)
    async def drop(self,s):
        assert s not in self.active
        self.dropped+=1
        self.tabs.pop(s,None)
    async def recycle(self,s,session):
        assert s not in self.active
        assert s in self.tabs
        self.reset_active.add(s)
        self.peak_reset=max(self.peak_reset,len(self.reset_active))
        try:
            await asyncio.sleep(.02)
            if s in self.defer: raise RecycleDeferred("fixture unsent draft")
            if s in self.fail: raise RuntimeError("fixture reset failed")
            self.resets+=1
        finally:
            self.reset_active.discard(s)

class RecycleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.b=Browser()
        self.ratio=.62
        self.block=False
        self.protected=set()
        self.p=DynamicPool(self.b,capacity=4,warm_spares=2,burst_reserve=2,
            recycle_idle=True,recycle_parallel=2,affinity_grace=.01,
            memory_ratio=lambda:self.ratio,high=.8,low=.75,critical=.9,
            maintenance_allowed=lambda:not self.block,
            protected_sessions=lambda:self.protected,
            evict_idle_on_demand=True,evict_idle_under_pressure=True,
            eager_replenish=True,replenish_idle=True,poll=.002)
        await self.p.start()
        await self.until(lambda:len(self.p.spares)==4)
    async def asyncTearDown(self):
        await self.p.close()
    async def until(self,pred,seconds=2):
        async with asyncio.timeout(seconds):
            while not pred(): await asyncio.sleep(.003)
    async def request(self,key,duration=.12):
        async with self.p.lease(session=key,timeout=.20) as (slot,_):
            self.assertNotIn(slot,self.b.reset_active)
            self.b.active.add(slot)
            try: await asyncio.sleep(duration)
            finally: self.b.active.remove(slot)
            return slot
    async def test_twenty_continuous_requests_no_recreate(self):
        for i in range(10):
            if i==3:self.ratio=.83
            if i==7:self.ratio=.73
            await asyncio.gather(self.request(f"{i}:a"),self.request(f"{i}:b"))
        await self.until(lambda:len(self.p.spares)==4)
        self.assertEqual(self.b.created,4)
        self.assertEqual(self.b.dropped,0)
        self.assertEqual(self.b.resets,20)
        self.assertEqual(self.p.peak_leased,2)
        self.assertEqual(self.b.peak_reset,2)
    async def test_protected_affinity_never_recycled(self):
        self.protected.add("a")
        s=await self.request("a",0)
        await asyncio.sleep(.05)
        self.assertEqual(self.p.owners[s],"a")
        self.assertEqual(await self.request("a",0),s)
        self.protected.clear()
        await self.until(lambda:len(self.p.spares)==4)
    async def test_deferred_preserves_owner(self):
        self.protected.add("draft")
        s=await self.request("draft",0)
        self.b.defer.add(s)
        self.protected.clear()
        await self.until(lambda:self.p.lifecycle_counts["recycle_deferred"]==1)
        self.assertEqual(self.p.owners[s],"draft")
        self.assertNotIn(s,self.p.spares)
        self.assertIn(s,self.b.tabs)
        self.assertEqual(self.b.dropped,0)
    async def test_failed_reset_replaced_once(self):
        self.protected.add("a")
        s=await self.request("a",0)
        self.b.fail.add(s)
        self.protected.clear()
        await self.until(lambda:self.b.created==5 and len(self.p.spares)==4)
        self.assertNotIn(s,self.b.tabs)
        self.assertEqual(self.b.dropped,1)
        self.assertFalse(self.p.closed)
    async def test_auth_pause_does_not_destroy_spares(self):
        self.block=True
        self.ratio=1
        await asyncio.sleep(.06)
        self.assertEqual(len(self.p.spares),4)
        self.assertEqual(self.b.dropped,0)
        with self.assertRaises(TimeoutError):await self.p.acquire("blocked",.02)
    async def test_critical_pressure_preserves_floor(self):
        self.ratio=.94
        await self.until(lambda:len(self.b.tabs)==2)
        await asyncio.sleep(.05)
        self.assertEqual(len(self.b.tabs),2)
        with self.assertRaises(TimeoutError):await self.p.acquire("blocked",.02)
        self.ratio=.83
        s=await self.request("available",0)
        self.assertIn(s,self.b.tabs)


class RecycleNavigationTests(unittest.IsolatedAsyncioTestCase):
    async def test_single_public_click_no_retry(self):
        from unittest.mock import AsyncMock, MagicMock, patch
        from chatgpt_web2api.spa_navigation import navigate_recycle_home,RECYCLE_NEW_CHAT
        d=MagicMock()
        d._cdp=AsyncMock(return_value={"result":{"result":{"value":"activated"}}})
        check=MagicMock()
        with patch("chatgpt_web2api.spa_navigation.wait_dom",AsyncMock(return_value=True)):
            self.assertTrue(await navigate_recycle_home(d,check))
        d._cdp.assert_awaited_once()
        self.assertFalse(d._cdp.await_args.kwargs["_retry"])
        self.assertIn('button[aria-label="New chat"]',RECYCLE_NEW_CHAT)
        self.assertIn("elementFromPoint",RECYCLE_NEW_CHAT)
        self.assertNotIn("send-button",RECYCLE_NEW_CHAT)
    async def test_uncertain_click_never_replayed(self):
        from unittest.mock import AsyncMock, MagicMock
        from chatgpt_web2api.spa_navigation import navigate_recycle_home
        d=MagicMock()
        d._cdp=AsyncMock(return_value={"error":{"message":"fixture"}})
        with self.assertRaises(RuntimeError):
            await navigate_recycle_home(d,MagicMock())
        d._cdp.assert_awaited_once()
    async def test_recycle_waits_for_hydrating_home(self):
        from unittest.mock import AsyncMock, MagicMock, patch
        from chatgpt_web2api.spa_navigation import navigate_recycle_home
        d=MagicMock()
        d._cdp=AsyncMock(return_value={"result":{"result":{"value":"activated"}}})
        d._js_strict=AsyncMock(return_value={"home":True,"idle":True})
        with patch("chatgpt_web2api.spa_navigation.wait_dom",AsyncMock(side_effect=[False,True])) as wait:
            self.assertTrue(await navigate_recycle_home(d,MagicMock()))
        self.assertEqual(wait.await_count,2)
        d._cdp.assert_awaited_once()
