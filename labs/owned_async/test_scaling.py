import asyncio
import unittest
from labs.owned_async.engine import Dispatcher
from labs.owned_async.scaling import plan,MIB

class ScaleTests(unittest.IsolatedAsyncioTestCase):
    def config(self,**kw):
        cfg=dict(requested=None,max_workers=8,min_workers=1,max_tabs=6,warm=1,memory_high=.8,
                 reserve_mib=320,per_tab_mib=128,workers_per_cpu=2,cpu_limit=1.5,ram_limit=1280*MIB)
        return plan(**(cfg|kw))

    def test_cpu_and_memory_caps(self):
        p=self.config()
        self.assertEqual(p["workers"],3)
        self.assertEqual(p["capacity"],5)

    def test_explicit_worker_limit_is_capped(self):
        self.assertEqual(self.config(requested=2)["workers"],2)
        self.assertEqual(self.config(requested=8)["workers"],3)

    def test_reject_insufficient_budget(self):
        with self.assertRaises(ValueError): self.config(ram_limit=384*MIB)
        with self.assertRaises(ValueError): self.config(min_workers=4)

    async def test_demand_scale_and_same_session_serialization(self):
        entered=[]; gate=asyncio.Event()
        async def run(job):
            entered.append(job.session)
            await gate.wait()
            return job.session
        async with Dispatcher(workers=3,min_workers=1) as engine:
            self.assertEqual(engine.target_workers(),1)
            jobs=[asyncio.create_task(engine.submit(s,run)) for s in ("a","a","b","c","d")]
            try:
                async with asyncio.timeout(2):
                    while len(entered)<3: await asyncio.sleep(.005)
                self.assertEqual(entered,["a","b","c"])
                self.assertEqual(engine.peak_active_workers,3)
            finally:
                gate.set()
                await asyncio.gather(*jobs)
            self.assertEqual(engine.target_workers(),1)
            self.assertEqual(entered.count("a"),2)

    async def test_pressure_shrinks_without_cancelling_active_jobs(self):
        ratio=[.2]; entered=[]; gate=asyncio.Event(); first=asyncio.Event()
        async def run(job):
            entered.append(job.session)
            if job.session=="a": await first.wait()
            else: await gate.wait()
            return job.session
        async with Dispatcher(workers=3,min_workers=1,pressure=lambda:ratio[0]) as e:
            a=asyncio.create_task(e.submit("a",run))
            b=asyncio.create_task(e.submit("b",run))
            async with asyncio.timeout(2):
                while len(entered)<2: await asyncio.sleep(.005)
            ratio[0]=.9
            c=asyncio.create_task(e.submit("c",run))
            try:
                await asyncio.sleep(.04)
                self.assertEqual(e.target_workers(),1)
                self.assertFalse(a.done()); self.assertFalse(b.done())
                first.set()
                await a
                await asyncio.sleep(.04)
                self.assertNotIn("c",entered)
                ratio[0]=.3
                async with asyncio.timeout(2):
                    while "c" not in entered: await asyncio.sleep(.02)
            finally:
                first.set();gate.set()
                await asyncio.gather(a,b,c)
