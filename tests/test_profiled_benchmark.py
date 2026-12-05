import tempfile
import unittest
from pathlib import Path
import json

from profiled_benchmark import paired_stats, resource_delta, atomic_report

class ProfiledBenchmarkTests(unittest.TestCase):
    def test_paired_failure_does_not_count_as_win(self):
        rows = [
            {"pair":1,"engine":"V10","ok":True,"seconds":6.0},
            {"pair":1,"engine":"Kestrel","ok":True,"seconds":5.0},
            {"pair":2,"engine":"V10","ok":True,"seconds":6.0},
            {"pair":2,"engine":"Kestrel","ok":False,"seconds":0.1},
        ]
        self.assertEqual(paired_stats(rows), {"pairs_seen":2,"valid_pairs":1,
            "kestrel_wins":1,"v10_wins":0,"ties":0,
            "median_delta_seconds":-1.0,"deltas_seconds":[-1.0]})

    def test_batches_do_not_collide(self):
        rows = [{"batch":b,"pair":1,"engine":name,"ok":True,"seconds":v}
                for b in (1,2) for name,v in (("V10",4),("Kestrel",5))]
        self.assertEqual(paired_stats(rows)["valid_pairs"],2)

    def test_duplicate_rejected(self):
        row={"pair":1,"engine":"V10","ok":True,"seconds":2}
        with self.assertRaises(ValueError):
            paired_stats([row,row])

    def test_cpu_units_and_memory(self):
        a={"usage_usec":1000000,"throttled_usec":100000,"memory_bytes":100*2**20}
        b={"usage_usec":4000000,"throttled_usec":600000,"memory_bytes":125*2**20}
        self.assertEqual(resource_delta(a,b,2),{"cpu_seconds":3.0,
            "cpu_average_cores":1.5,"throttled_seconds":0.5,
            "memory_before_mib":100.0,"memory_after_mib":125.0})
        with self.assertRaises(ValueError):
            resource_delta(b,a,2)

    def test_atomic_report_replaces_old_file(self):
        with tempfile.TemporaryDirectory() as td:
            p=Path(td)/"report.json"
            atomic_report(p,{"a":1})
            atomic_report(p,{"b":2})
            self.assertEqual(json.loads(p.read_text()),{"b":2})
            self.assertEqual(list(Path(td).iterdir()),[p])

if __name__ == "__main__":
    unittest.main()