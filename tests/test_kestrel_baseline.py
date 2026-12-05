import json
from pathlib import Path
import unittest

class BaselineTests(unittest.TestCase):
    def test_baseline_validity(self):
        rows=json.loads((Path(__file__).resolve().parents[1]/'benchmark-live-existing.json').read_text())
        self.assertEqual(len(rows),2)
        a,b=rows
        self.assertEqual(a['http'],200)
        self.assertEqual(b['http'],200)
        self.assertEqual(a['answer'],b['answer'])
        self.assertEqual(a['seconds'],6.227)
        self.assertEqual(b['seconds'],10.397)
        self.assertGreater(b['seconds'],a['seconds'])
