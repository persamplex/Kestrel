import asyncio
import unittest
from labs.owned_async.pool import LazyTabPool

class FakeBrowser:
    def __init__(self):
        self.tabs={}
        self.created=[]
        self.dropped=[]
    async def create(self,slot):
        assert slot not in self.tabs
        self.tabs[slot]=(slot,object())
        self.created.append(slot)
    async def drop(self,slot):
        self.tabs.pop(slot,None)
        self.dropped.append(slot)

class AdaptiveTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.b=FakeBrowser()
        self.ratio=0
        self.p=LazyTabPool(self.b,capacity=3,idle_seconds=.08,memory_ratio=lambda:self.ratio)
    async def asyncTearDown(self):
        await self.p.close()
    async def test_same_session_reuses(self):
        async with self.p.lease(session="a") as first: pass
        async with self.p.lease(session="a") as second: pass
        self.assertIs(first[1],second[1])
        self.assertEqual(len(self.b.created),1)
    async def test_distinct_session_never_reuses_state(self):
        async with self.p.lease(session="a") as first: pass
        async with self.p.lease(session="b") as second: pass
        self.assertIsNot(first[1],second[1])
    async def test_duplicate_waits(self):
        async with self.p.lease(session="a"):
            with self.assertRaises(TimeoutError):
                async with self.p.lease(timeout=.02,session="a"): pass
        self.assertEqual(len(self.b.created),1)
    async def test_lru(self):
        for name in "abc":
            async with self.p.lease(session=name): pass
        async with self.p.lease(session="a"): pass
        async with self.p.lease(session="d"): pass
        self.assertEqual(self.b.dropped,[1])
    async def test_active_not_evicted(self):
        async with self.p.lease(session="a") as (active,_):
            for name in "bc":
                async with self.p.lease(session=name): pass
            self.ratio=.90
            async with self.p.condition:
                await self.p._maintain()
            self.assertIn(active,self.b.tabs)
            self.assertNotIn(active,self.b.dropped)
    async def test_idle_ttl(self):
        async with self.p.lease(session="a"): pass
        await asyncio.sleep(.2)
        self.assertFalse(self.b.tabs)
    async def test_failed_lease_drops(self):
        with self.assertRaises(ValueError):
            async with self.p.lease(session="a"): raise ValueError()
        self.assertFalse(self.b.tabs)
        self.assertFalse(self.p.leased)
    async def test_cancelled_lease_drops(self):
        ready=asyncio.Event()
        async def hold():
            async with self.p.lease(session="a"):
                ready.set()
                await asyncio.Future()
        t=asyncio.create_task(hold())
        await ready.wait()
        t.cancel()
        with self.assertRaises(asyncio.CancelledError): await t
        self.assertFalse(self.p.leased)
        self.assertFalse(self.b.tabs)
    async def test_anonymous_owners_not_reused(self):
        async with self.p.lease() as first: pass
        async with self.p.lease() as second: pass
        self.assertIsNot(first[1],second[1])

if __name__=="__main__": unittest.main()
