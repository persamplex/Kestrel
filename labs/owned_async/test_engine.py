import asyncio
import unittest
from labs.owned_async.engine import Dispatcher, Busy, StageTimeout

class EngineTests(unittest.IsolatedAsyncioTestCase):
    async def test_parallel_independent_fifo_same_session(self):
        started=[]; gate=asyncio.Event()
        async def run(job):
            started.append(job.session)
            await gate.wait()
            return job.session
        async with Dispatcher(workers=2) as engine:
            tasks=[asyncio.create_task(engine.submit(s,run)) for s in ("a","a","b")]
            try:
                async with asyncio.timeout(2):
                    while len(started)<2: await asyncio.sleep(.001)
                self.assertEqual(started,["a","b"])
            finally:
                gate.set()
                await asyncio.gather(*tasks)
            self.assertEqual(started,["a","b","a"])

    async def test_queue_limit_and_timeout(self):
        gate=asyncio.Event(); entered=asyncio.Event()
        async def run(job):
            entered.set(); await gate.wait()
        async with Dispatcher(workers=1,queue_limit=1,queue_timeout=.05) as engine:
            a=asyncio.create_task(engine.submit("a",run))
            await entered.wait()
            b=asyncio.create_task(engine.submit("b",run))
            await asyncio.sleep(.005)
            with self.assertRaises(Busy): await engine.submit("c",run)
            with self.assertRaises(TimeoutError): await b
            gate.set(); await a
            self.assertEqual(len(engine.pending),0)

    async def test_cancel_active_and_release_session(self):
        entered=asyncio.Event(); ended=asyncio.Event()
        async def run(job):
            entered.set()
            try: await asyncio.Event().wait()
            finally: ended.set()
        async with Dispatcher(workers=1) as engine:
            task=asyncio.create_task(engine.submit("a",run))
            await entered.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError): await task
            await asyncio.wait_for(ended.wait(),1)
            async def ok(job): return "ok"
            result,_=await asyncio.wait_for(engine.submit("a",ok),1)
            self.assertEqual(result,"ok")

    async def test_timeout_unknown_never_replayed(self):
        calls=[]
        async def run(job):
            job.status="submitting"
            calls.append(job)
            await job.stage("submission",.01,lambda:asyncio.sleep(1))
        async with Dispatcher() as engine:
            with self.assertRaises(StageTimeout): await engine.submit("a",run)
        self.assertEqual(len(calls),1)
        self.assertEqual(calls[0].status,"unknown")

    async def test_cancel_queued_never_runs(self):
        gate=asyncio.Event(); entered=asyncio.Event(); calls=[]
        async def run(job):
            calls.append(job.session); entered.set(); await gate.wait()
        async with Dispatcher(workers=1) as engine:
            a=asyncio.create_task(engine.submit("a",run))
            await entered.wait()
            b=asyncio.create_task(engine.submit("b",run))
            await asyncio.sleep(.005); b.cancel()
            with self.assertRaises(asyncio.CancelledError): await b
            gate.set(); await a
        self.assertEqual(calls,["a"])

    async def test_logs_do_not_contain_session_or_exception_text(self):
        async def run(job): raise RuntimeError("PRIVATE_MESSAGE")
        async with Dispatcher() as engine:
            with self.assertLogs("owned_async",level="INFO") as logs:
                with self.assertRaises(RuntimeError): await engine.submit("PRIVATE_SESSION",run)
            line=logs.output[0]
            self.assertNotIn("PRIVATE_SESSION",line)
            self.assertNotIn("PRIVATE_MESSAGE",line)
            self.assertIn("RuntimeError",line)
