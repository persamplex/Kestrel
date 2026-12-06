import unittest, asyncio
from labs.owned_async.dynamic_pool import DynamicPool
from labs.owned_async.test_dynamic import FakeBrowser
class WarmSparesTests(unittest.IsolatedAsyncioTestCase):
    async def test_two_ready_and_distinct(self):
        b=FakeBrowser(); p=DynamicPool(b,capacity=4,warm_spares=2,poll=.01)
        try:
            await p.wait_ready(); self.assertEqual(len(b.ready),2)
            async with p.lease(session="a") as (a,_):
                async with p.lease(session="b") as (b_slot,_):
                    self.assertNotEqual(a,b_slot)
            await p.wait_ready(); self.assertEqual(len(b.tabs),4)
        finally: await p.close()
    async def test_pressure_drops_only_spares(self):
        b=FakeBrowser(); ratio=[.2]; p=DynamicPool(b,capacity=4,warm_spares=2,poll=.01,memory_ratio=lambda:ratio[0])
        try:
            await p.wait_ready()
            async with p.lease(session="a") as (a,_): pass
            await p.wait_ready(); ratio[0]=.95; await asyncio.sleep(.06)
            self.assertEqual(set(b.tabs),{a})
        finally: await p.close()
    async def test_preparation_defers_active_reuse_but_serves_new_demand(self):
        b=FakeBrowser(); p=DynamicPool(b,capacity=4,warm_spares=1,prepare_delay=.15,poll=.01)
        try:
            await p.wait_ready()
            async with p.lease(session="a") as (a,_):
                await asyncio.sleep(.03); self.assertIsNone(p.spare)
                async with p.lease(session="b",timeout=1) as (b_slot,_): self.assertNotEqual(a,b_slot)
            self.assertIsNone(p.spare)
            async with p.lease(session="a") as (a2,_):
                self.assertEqual(a,a2); await asyncio.sleep(.03); self.assertIsNone(p.spare)
            await p.wait_ready(timeout=1)
        finally: await p.close()
