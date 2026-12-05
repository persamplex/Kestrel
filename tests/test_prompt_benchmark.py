import unittest
from prompt_benchmark import schedule, stages_for, report, PROMPTS
class PromptBenchmarkTests(unittest.TestCase):
    def test_schedule(self):
        for i in range(3):
            s=list(schedule(i))
            self.assertEqual(len(s),6)
            self.assertEqual(set(s),{(p,e) for p in PROMPTS for e in ("V10","Kestrel")})
        self.assertNotEqual(list(schedule(0))[0],list(schedule(1))[0])
    def test_match_exact_id(self):
        logs="Kestrel request id=other timings={'total_ms':2}\nKestrel request id=test timings={'total_ms':5,'secret':'ignore'}"
        self.assertEqual(stages_for("test",logs),{"total_ms":5})
        self.assertEqual(stages_for("missing",logs),{})
    def test_failure_not_fast_success(self):
        r=report([{"engine":"Kestrel","variant":"short","seconds":0.1,"ok":False}])
        self.assertEqual(r["summary"]["Kestrel"]["short"]["failed"],1)
        self.assertIsNone(r["summary"]["Kestrel"]["short"]["p50_seconds"])
