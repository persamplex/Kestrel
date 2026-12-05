import asyncio
import time
import unittest
from unittest.mock import MagicMock
from chatgpt_web2api.identity_listener import CaptureScope, CaptureResult
from chatgpt_web2api.kestrel import active_trace, mark_observed

class ObservationTiming(unittest.IsolatedAsyncioTestCase):
    async def test_only_matched_identity_gets_timestamp(self):
        for reason,uuid,expected in [("matched","fixture",True),("scope_closed",None,False),("other","fixture",False)]:
            s=CaptureScope(MagicMock(),"hash",None,None,1)
            s._arm()
            before=time.monotonic()
            s._resolve(CaptureResult(uuid=uuid,reason=reason))
            if expected:
                self.assertGreaterEqual(s.matched_at,before)
                self.assertLessEqual(s.matched_at,time.monotonic())
            else:
                self.assertIsNone(s.matched_at)
            s.close()

    async def test_late_match_does_not_change_closed_scope(self):
        s=CaptureScope(MagicMock(),"hash",None,None,1)
        s._arm();s.close()
        s._resolve(CaptureResult(uuid="fixture",reason="matched"))
        self.assertIsNone(s.matched_at)

    def test_out_of_window_timestamp_ignored(self):
        now=time.monotonic()
        trace={"marks":{"received":now-1}}
        token=active_trace.set(trace)
        try:
            for t in (None,now-2,now+100,float("nan"),"bad"):
                mark_observed("identity_matched",t)
            self.assertNotIn("identity_matched",trace["marks"])
            mark_observed("identity_matched",now)
            self.assertEqual(trace["marks"]["identity_matched"],now)
            mark_observed("identity_matched",now-.1)
            self.assertEqual(trace["marks"]["identity_matched"],now)
        finally:active_trace.reset(token)
