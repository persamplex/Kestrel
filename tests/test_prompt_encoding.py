import json
import os
import unittest
from unittest.mock import patch

from chatgpt_web2api import json_bridge as bridge
from chatgpt_web2api.input_guard import assess, escape_diagnostics


class PromptEncodingTests(unittest.TestCase):
    def test_lossless_unicode_escapes(self):
        value={"protocol":"kestrel-json-v1","request":{
            "messages":[{"role":"user","content":'سلام 😀 "quoted" \\path\\file \n\t literal \\u0022 \\n \\u005c'}],
            "tools":[{"function":{"name":"lookup","description":'Use "q" and \\ literally',
                "parameters":{"type":"object","properties":{'a"b\\c':{"type":"string"}}}}}]}}
        with patch.dict(os.environ,{"KESTREL_PROMPT_ENCODING":"unicode_escapes"}):
            encoded=bridge.encode_prompt(value)
        self.assertEqual(bridge.strict_loads(encoded),value)
        self.assertIn(r'\u0022',encoded)
        self.assertIn(r'\u005c',encoded)
        self.assertNotIn(r'\"',encoded)
        self.assertEqual(assess(json.dumps(value,ensure_ascii=False),encoded),{"input_guard_status":"equivalent"})

    def test_auto_threshold_and_standard_fallback(self):
        small={"value":'"\\'}
        large={"value":'"\\'*9000}
        for value in (small,large):
            raw=json.dumps(value,ensure_ascii=False,separators=(",",":"),allow_nan=False)
            with patch.dict(os.environ,{"KESTREL_PROMPT_ENCODING":"standard"}):
                self.assertEqual(bridge.encode_prompt(value),raw)
            with patch.dict(os.environ,{"KESTREL_PROMPT_ENCODING":"auto"}):
                wire=bridge.encode_prompt(value)
            self.assertEqual(bridge.strict_loads(wire),value)
            self.assertEqual(wire==raw,value==small)
        raw=json.dumps(small,ensure_ascii=False,separators=(",",":"),allow_nan=False)
        with patch.object(bridge,"MAX_JSON",len(raw.encode())),patch.dict(os.environ,{"KESTREL_PROMPT_ENCODING":"unicode_escapes"}):
            self.assertEqual(bridge.encode_prompt(small),raw)

    def test_shared_plain_and_tool_protocols(self):
        value='سلام "quote" \\code\\path\n'+('"\\'*9000)
        base={"model":"GPT-6.2-instant","messages":[{"role":"user","content":value}]}
        tool={"type":"function","function":{"name":"lookup","parameters":{"type":"object"}}}
        for body in (base,{**base,"tools":[tool]},{**base,"tools":[tool],"stream":True}):
            with self.subTest(body=bool(body.get("tools"))):
                with patch.dict(os.environ,{"KESTREL_PROMPT_ENCODING":"standard"}):
                    standard=bridge.prompt(body,body["model"])
                with patch.dict(os.environ,{"KESTREL_PROMPT_ENCODING":"auto"}):
                    encoded=bridge.prompt(body,body["model"])
                self.assertNotEqual(standard,encoded)
                self.assertEqual(bridge.strict_loads(standard),bridge.strict_loads(encoded))
                self.assertEqual(bridge.strict_loads(encoded)["request"]["messages"][0]["content"],value)

    def test_boundary_diagnostics_redacted(self):
        value={"protocol":"kestrel-json-v1","request":{"content":'private "marker"'}}
        expected=json.dumps(value,separators=(",",":"))
        start=expected.index(r'\"')+1
        actual=expected[:start]+"\\"+expected[start:]
        self.assertEqual(escape_diagnostics(expected,actual),{
            "input_guard_first_difference":start,
            "input_guard_boundary_kind":"escaped_quote",
            "input_guard_backslash_inserted":True})
        self.assertNotIn("private",json.dumps(escape_diagnostics(expected,actual)))
        self.assertEqual(escape_diagnostics(expected,expected),{})
