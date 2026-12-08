import json
import unittest
from unittest.mock import patch
from chatgpt_web2api.input_guard import assess, mode

EXPECTED='{"protocol":"kestrel-json-v1","request":{"messages":[{"content":"fixture_value"}]}}'

class InputGuardTests(unittest.TestCase):
    def test_equivalent_reformatted_json(self):
        actual=json.dumps(json.loads(EXPECTED),indent=2,sort_keys=True)
        self.assertEqual(assess(EXPECTED,actual),{"input_guard_status":"equivalent"})

    def test_invalid_escape_is_classified_without_payload(self):
        actual=EXPECTED.replace("fixture_value","fixture"+chr(92)+"_value")
        d=assess(EXPECTED,actual)
        self.assertEqual(d["input_guard_status"],"invalid_json")
        self.assertEqual(d["input_guard_error_kind"],"invalid_escape")
        self.assertNotIn("fixture",json.dumps(d))

    def test_changed_semantics_and_duplicate_keys(self):
        self.assertEqual(assess(EXPECTED,EXPECTED.replace("fixture_value","changed"))["input_guard_status"],"changed_json")
        self.assertEqual(assess(EXPECTED,EXPECTED[:-1]+',"protocol":"kestrel-json-v1"}')["input_guard_status"],"invalid_json")

    def test_modes(self):
        for v in ("audit","strict","off","garbage"):
            with patch.dict("os.environ",{"KESTREL_INPUT_GUARD":v}):
                self.assertEqual(mode(),v if v!="garbage" else "audit")

    def test_unrelated_text(self):
        self.assertEqual(assess("ordinary message","other"),{"input_guard_status":"not_applicable"})
