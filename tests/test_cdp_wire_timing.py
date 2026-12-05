"""Transport timing preserves overlap semantics and never records payloads."""
import asyncio
import os
import unittest
from collections import Counter
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from chatgpt_web2api.cdp_transport import CDPTransport, wire_durations, wire_label
from chatgpt_web2api.kestrel import active_trace, record_wire_timing

class WireTimingTests(unittest.IsolatedAsyncioTestCase):
    def test_partition(self):
        self.assertEqual(wire_durations(0,2000000,12000000,13000000),
            {"total_ms":13,"send_ms":2,"response_ms":10,"resume_ms":1,"overlap_ms":0})
        self.assertEqual(wire_durations(0,12000000,2000000,13000000),
            {"total_ms":13,"send_ms":12,"response_ms":0,"resume_ms":1,"overlap_ms":10})
        self.assertIsNone(wire_durations(10,9,11,12))

    def test_allowlisted_labels(self):
        self.assertEqual(wire_label("Input.dispatchMouseEvent",{"type":"mouseReleased","x":123}),"mouseReleased")
        self.assertEqual(wire_label("Runtime.evaluate",{"expression":"sensitive"}),"evaluate")
        self.assertIsNone(wire_label("Input.dispatchMouseEvent",{"type":"sensitive"}))
        self.assertIsNone(wire_label("Network.getResponseBody",{}))

    def test_aggregation_and_closed_trace(self):
        trace={}
        token=active_trace.set(trace)
        try:
            t=wire_durations(0,1000000,4000000,5000000)
            record_wire_timing("mousePressed",t)
            record_wire_timing("mousePressed",t)
            record_wire_timing("sensitive",t)
            trace["closed"]=True
            record_wire_timing("evaluate",t)
            self.assertEqual(trace["wire"],{"mousePressed":{"n":2,"total_ms":10,"send_ms":2,"response_ms":6,"resume_ms":2,"overlap_ms":0}})
        finally:active_trace.reset(token)

    async def test_cancelled_send_cleans_up_without_retry(self):
        d=SimpleNamespace(_msg_id=0,_pending={},_ws=SimpleNamespace(send=AsyncMock(side_effect=asyncio.CancelledError)),reconnect=AsyncMock())
        transport=CDPTransport(d)
        with self.assertRaises(asyncio.CancelledError):
            await transport._cdp("Input.dispatchMouseEvent",{"type":"mousePressed"},_retry=False)
        self.assertEqual(d._pending,{})
        self.assertEqual(transport._timed,{})
        d.reconnect.assert_not_awaited()

    async def test_measure_completed_command(self):
        import json,time
        d=SimpleNamespace(_msg_id=0,_pending={},reconnect=AsyncMock())
        transport=CDPTransport(d)
        async def send(payload):
            mid=json.loads(payload)["id"]
            transport._timed[mid]["resolved"]=time.monotonic_ns()
            d._pending[mid].set_result({"id":mid,"result":{}})
        d._ws=SimpleNamespace(send=send)
        trace={"cdp_calls":0,"methods":Counter()}
        token=active_trace.set(trace)
        try:
            with patch.dict(os.environ,{"KESTREL_CDP_TIMING":"1"}):
                result=await transport._cdp("Input.dispatchMouseEvent",{"type":"mouseReleased","x":999},_retry=False)
            self.assertEqual(result["id"],1)
            self.assertEqual(trace["wire"]["mouseReleased"]["n"],1)
            self.assertNotIn("999",str(trace["wire"]))
            self.assertEqual(d._pending,{})
            self.assertEqual(transport._timed,{})
        finally:active_trace.reset(token)

if __name__=="__main__":
    unittest.main()
