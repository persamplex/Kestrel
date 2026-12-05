import unittest
from paired_benchmark import summary

class BenchmarkTests(unittest.TestCase):
    def test_errors_not_counted_as_fast_responses(self):
        rows=[{"ok":True,"seconds":6.2},{"ok":False,"seconds":0.1},{"ok":True,"seconds":10.4}]
        self.assertEqual(summary(rows),{"n":3,"successful":2,"failed":1,"p50_seconds":8.3,"p95_seconds":10.4})
    def test_empty_success_sample(self):
        self.assertEqual(summary([{"ok":False,"seconds":0.1}])["p50_seconds"],None)

if __name__=="__main__":
    unittest.main()
