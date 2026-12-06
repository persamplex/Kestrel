import asyncio
import unittest
from labs.owned_async.dynamic_pool import DynamicPool
from labs.owned_async.test_dynamic import FakeBrowser

class FIFOTests(unittest.IsolatedAsyncioTestCase):
    async def test_oldest_new_waiter_gets_next_spare(self):
        b=FakeBrowser()
        p=DynamicPool(b,capacity=5,warm_spares=1,poll=.001)
        entered=[]
        gate=asyncio.Event()
        try:
            await p.wait_ready()
            async with p.lease(session="first"):
                # Suppress allocation until both ordered waiters are registered.
                p.high=.8
                p.memory_ratio=lambda: .95
                async def run(name):
                    async with p.lease(session=name,timeout=2):
                        entered.append(name)
                        await gate.wait()
                a=asyncio.create_task(run("older"))
                await asyncio.sleep(.01)
                bjob=asyncio.create_task(run("newer"))
                await asyncio.sleep(.01)
                self.assertEqual(p._oldest_new_waiter(),"older")
                p.memory_ratio=lambda: .2
                try:
                    async with asyncio.timeout(1):
                        while len(entered)<2: await asyncio.sleep(.005)
                    self.assertEqual(entered,["older","newer"])
                    self.assertEqual(p.peak_leased,3)
                finally:
                    gate.set()
                    await asyncio.gather(a,bjob)
        finally:
            await p.close()
