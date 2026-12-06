import asyncio
import unittest
from labs.owned_async.dynamic_pool import DynamicPool

class FakeBrowser:
    def __init__(self): self.tabs={}; self.ready=set()
    async def create(self,s): self.tabs[s]=(s,object())
    async def prepare(self,s): self.ready.add(s)
    async def drop(self,s): self.tabs.pop(s,None); self.ready.discard(s)

class DynamicTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.b=FakeBrowser(); self.now=0; self.ratio=.2
        self.p=DynamicPool(self.b,capacity=12,clock=lambda:self.now,memory_ratio=lambda:self.ratio,poll=.01)
        await self.p.wait_ready()
    async def asyncTearDown(self): await self.p.close()
    async def test_many_sessions_and_spare(self):
        slots=[]
        for i in range(10):
            async with self.p.lease(session=i) as (s,t):
                self.assertIn(s,self.b.ready); slots.append(s)
        await self.p.wait_ready()
        self.assertEqual(len(set(slots)),10)
        self.assertEqual(len(self.b.tabs),11)
        for i in range(10):
            async with self.p.lease(session=i) as (s,t): self.assertEqual(s,slots[i])
        self.assertEqual(self.p.hits,10)
    async def test_sliding_300_seconds(self):
        async with self.p.lease(session="a") as (s,t): pass
        self.now=299
        async with self.p.lease(session="a") as (s2,t2): self.assertEqual(s,s2)
        self.now=301; await asyncio.sleep(.04)
        self.assertIn(s,self.b.tabs)
        self.now=598; await asyncio.sleep(.04); self.assertIn(s,self.b.tabs)
        self.now=600; await asyncio.sleep(.04); self.assertNotIn(s,self.b.tabs)
    async def test_pressure_preserves_unexpired_and_active(self):
        async with self.p.lease(session="a") as (s,t): pass
        await self.p.wait_ready()
        self.ratio=.90
        await asyncio.sleep(.05)
        self.assertIsNone(self.p.spare); self.assertIn(s,self.b.tabs)
        async with self.p.lease(session="a") as (s2,t2):
            self.now=1000; await asyncio.sleep(.03); self.assertIn(s2,self.b.tabs)
        with self.assertRaises(TimeoutError): await self.p.acquire("new",.03)
        self.ratio=.5
        await self.p.wait_ready()
    async def test_duplicate_wait_and_cancellation(self):
        async with self.p.lease(session="a") as (s,t):
            duplicate=asyncio.create_task(self.p.acquire("a",1))
            await asyncio.sleep(.02); self.assertFalse(duplicate.done())
            duplicate.cancel()
            with self.assertRaises(asyncio.CancelledError): await duplicate
        async with self.p.lease(session="a") as (s2,t2): self.assertEqual(s,s2)
    async def test_failure_destroys_context(self):
        with self.assertRaises(ValueError):
            async with self.p.lease(session="a") as (s,t): raise ValueError()
        self.assertNotIn(s,self.b.tabs)
        async with self.p.lease(session="a") as (s2,t2): self.assertNotEqual(s,s2)
