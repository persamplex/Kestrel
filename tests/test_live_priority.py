"""Regression coverage for live renderer priority and CDP fairness."""
import asyncio
import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from chatgpt_web2api.server_login import live_renderer_flags
from chatgpt_web2api.dynamic_pool import DynamicPool
from chatgpt_web2api.cdp_transport import CDPTransport
from chatgpt_web2api.network_reply import NetworkReply


class LivePriorityTests(unittest.TestCase):
    def test_persistent_browser_only_and_operator_opt_out(self):
        config=SimpleNamespace(chrome=SimpleNamespace(extra_args=["--disable-renderer-backgrounding"]))
        with patch.dict(os.environ,{"KESTREL_LIVE_RENDERER_PRIORITY":"1"}):
            self.assertEqual(live_renderer_flags(config,keep_browser=True),
                ["--disable-background-timer-throttling","--disable-backgrounding-occluded-windows"])
            self.assertEqual(live_renderer_flags(config,keep_browser=False),[])
        with patch.dict(os.environ,{"KESTREL_LIVE_RENDERER_PRIORITY":"0"}):
            self.assertEqual(live_renderer_flags(config,keep_browser=True),[])

    def test_speculative_warmup_deferred_but_real_demand_admitted(self):
        pool=DynamicPool(SimpleNamespace(),capacity=8,warm_spares=2,prefer_live=True,eager_replenish=True)
        self.assertTrue(pool._prepare_allowed())
        pool.owners[0]="active"
        pool.leased.add(0)
        self.assertFalse(pool._prepare_allowed())
        pool.waiters["active"]=1
        self.assertFalse(pool._prepare_allowed())
        pool.waiters["new"]=1
        self.assertTrue(pool._prepare_allowed())
        pool.spares.append(1)
        self.assertFalse(pool._prepare_allowed())
        pool.waiters["another"]=1
        self.assertTrue(pool._prepare_allowed())
        pool.preparing[2]=object()
        self.assertFalse(pool._prepare_allowed())
        pool.leased.clear()
        self.assertTrue(pool._prepare_allowed())
        self.assertEqual(pool.idle_seconds,300)


class LiveTransportTests(unittest.IsolatedAsyncioTestCase):
    async def test_scoped_live_data_yields_reader_to_waiting_consumer(self):
        wake=asyncio.Event()
        seen=[]
        ready=asyncio.Event()
        async def consumer():
            ready.set()
            await wake.wait()
            seen.append("consumer")
        task=asyncio.create_task(consumer())
        await ready.wait()
        messages=iter([json.dumps({"method":"Network.dataReceived","params":{}}),
                       json.dumps({"method":"Network.loadingFinished","params":{}})])
        async def recv():
            try:return next(messages)
            except StopIteration:raise asyncio.CancelledError()
        def data(msg):
            seen.append("data")
            wake.set()
            return True
        def finish(msg):seen.append("finish")
        d=SimpleNamespace(_ws=SimpleNamespace(recv=recv),_pending={},
            _cdp_event_handlers={"Network.dataReceived":data,"Network.loadingFinished":finish})
        with self.assertRaises(asyncio.CancelledError):
            await CDPTransport(d)._reader_loop()
        await task
        self.assertEqual(seen,["data","consumer","finish"])

    async def test_metadata_measures_data_delivery_without_payload(self):
        n=NetworkReply()
        n.note_data_frame(100)
        n.note_data_frame(100.5)
        d=n.live_diagnostics()
        self.assertEqual(d["sse_data_frames"],2)
        self.assertEqual(d["sse_data_cdp_span_ms"],500)
        self.assertIsNotNone(d["sse_data_arrival_span_ms"])
        self.assertIsNone(d["sse_first_public_to_done_ms"])
        self.assertEqual(d["sse_public_updates"],0)
