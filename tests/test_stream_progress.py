import unittest
from chatgpt_web2api.stream_progress import StreamProgress,MAX_FRAMES,HEARTBEAT_SECONDS

class ProgressTests(unittest.TestCase):
    def test_fixed_status_and_bounded_heartbeat(self):
        t=[0]
        p=StreamProgress(clock=lambda:t[0])
        first=p.frame("sending")
        self.assertEqual(first["metadata"]["source"],"kestrel")
        self.assertEqual(first["text"],"Kestrel · Sending")
        self.assertIsNone(p.frame("arbitrary upstream thought"))
        self.assertIsNone(p.frame("sending"))
        t[0]=HEARTBEAT_SECONDS-1
        self.assertIsNone(p.frame("sending",heartbeat=True))
        t[0]=HEARTBEAT_SECONDS
        tick=p.frame("sending",heartbeat=True)
        self.assertTrue(tick["metadata"]["heartbeat"])
        self.assertEqual(tick["text"],f" · {HEARTBEAT_SECONDS}s elapsed")
        self.assertEqual(p.frame("waiting")["text"]," → Waiting for model")
        for _ in range(MAX_FRAMES*2):
            t[0]+=HEARTBEAT_SECONDS
            p.frame("waiting",heartbeat=True)
        self.assertEqual(p.count,MAX_FRAMES)

    def test_repair_trail_is_compact_even_without_linebreaks(self):
        p=StreamProgress(clock=lambda:0)
        phases=("sending","waiting","receiving","validating","repairing",
                "sending","waiting","receiving","validating","validated")
        frames=[x for phase in phases if (x:=p.frame(phase)) is not None]
        text=" ".join("".join(f["text"] for f in frames).split())
        self.assertEqual(text,"Kestrel · Sending → Waiting for model → Receiving → Validating → Correcting JSON → Awaiting correction → Receiving correction → Validating → Validated")
        self.assertEqual(text.count("Kestrel"),1)
        self.assertEqual([f["metadata"]["sequence"] for f in frames],list(range(1,10)))
        self.assertEqual(frames[-1]["metadata"]["label"],"Validated")

    def test_catalog_followup_and_failure(self):
        p=StreamProgress(clock=lambda:0)
        p.frame("sending")
        self.assertEqual(p.frame("catalog")["text"]," → Refreshing tool catalog")
        self.assertIsNone(p.frame("sending"))
        self.assertEqual(p.frame("receiving")["metadata"]["label"],"Receiving after tool refresh")
        self.assertEqual(p.frame("failed")["text"]," → Stopped: API error")
