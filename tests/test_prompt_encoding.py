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
            self.assertNotEqual(wire,raw)
        raw=json.dumps(small,ensure_ascii=False,separators=(",",":"),allow_nan=False)
        with patch.object(bridge,"MAX_JSON",len(raw.encode())),patch.dict(os.environ,{"KESTREL_PROMPT_ENCODING":"auto"}):
            self.assertEqual(bridge.encode_prompt(small),raw)
        with patch.object(bridge,"MAX_JSON",len(raw.encode())),patch.dict(os.environ,{"KESTREL_PROMPT_ENCODING":"unicode_escapes"}):
            with self.assertRaises(bridge.PromptTooLarge):
                bridge.check_prompt_budget(bridge.encode_prompt(small))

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

    def test_markdown_safe_protects_short_and_long_json_strings(self):
        punct="".join(sorted(bridge.MARKDOWN_PUNCTUATION))
        for repeat in (1,1000):
            value={"protocol":"kestrel-json-v1","request":{
                "messages":[{"role":"user","content":('سلام '+punct+' "\\\\ literal \\u0022 \n')*repeat}],
                "tools":[{"function":{"name":"mcp_lookup-file","description":"[link](https://example.com) # markdown"}}]}}
            with patch.dict(os.environ,{"KESTREL_PROMPT_ENCODING":"markdown_safe"}):
                wire=bridge.encode_prompt(value)
            self.assertEqual(bridge.strict_loads(wire),value)
            for match in bridge._PROMPT_STRING.finditer(wire):
                self.assertFalse(any(c in match.group()[1:-1] for c in bridge.MARKDOWN_PUNCTUATION))
            self.assertNotIn(r'\"',wire)
            # A simulated Markdown escape pass on string data cannot add
            # punctuation escapes to this representation.
            simulated=bridge._PROMPT_STRING.sub(lambda m:''.join(
                '\\'+c if c in bridge.MARKDOWN_PUNCTUATION else c for c in m.group()),wire)
            self.assertEqual(simulated,wire)

    def test_serializer_insertion_only_diagnostics(self):
        from chatgpt_web2api.input_guard import serializer_diagnostics
        expected='{"value":"[private]"}'
        actual=expected.replace("[","\\[").replace("]","\\]")
        d=serializer_diagnostics(expected,actual)
        self.assertEqual(d["input_guard_serializer_pattern"],"backslash_insertions_only")
        self.assertEqual(d["input_guard_inserted_markdown"],2)
        self.assertNotIn("private",json.dumps(d))
        self.assertEqual(serializer_diagnostics(expected,actual.replace("private","changed")),
                         {"input_guard_serializer_pattern":"other"})

    def test_adaptive_budget_limits_optional_expansion(self):
        value={"protocol":"kestrel-json-v1","request":{"content":("سلام [link] (file) *text* _name_ .-:; "*2500)}}
        with patch.dict(os.environ,{"KESTREL_PROMPT_ENCODING":"auto","KESTREL_PROMPT_MAX_BYTES":"150000"}):
            raw=json.dumps(value,ensure_ascii=False,separators=(",",":"))
            wire=bridge.encode_prompt(value)
            bridge.check_prompt_budget(wire)
            self.assertLessEqual(len(wire.encode()),min(150000,len(raw.encode())+max(4096,len(raw.encode())//8)))
            self.assertEqual(bridge.strict_loads(wire),value)
            self.assertNotEqual(wire,raw)
        with patch.dict(os.environ,{"KESTREL_PROMPT_ENCODING":"markdown_safe","KESTREL_PROMPT_MAX_BYTES":"150000"}):
            full=bridge.encode_prompt(value)
            self.assertGreater(len(full.encode()),len(wire.encode()))
            with self.assertRaises(bridge.PromptTooLarge):bridge.check_prompt_budget(full)

    def test_adaptive_mandatory_escape_and_budget_fallback(self):
        value={"protocol":"kestrel-json-v1","request":{"content":'"\\'*100}}
        raw=json.dumps(value,ensure_ascii=False,separators=(",",":"))
        size=len(raw.encode())
        with patch.dict(os.environ,{"KESTREL_PROMPT_ENCODING":"auto","KESTREL_PROMPT_MAX_BYTES":str(size)}):
            self.assertEqual(bridge.encode_prompt(value),raw)
            bridge.check_prompt_budget(raw)
        with patch.dict(os.environ,{"KESTREL_PROMPT_ENCODING":"auto","KESTREL_PROMPT_MAX_BYTES":str(size-1)}):
            with self.assertRaises(bridge.PromptTooLarge) as ctx:bridge.check_prompt_budget(bridge.encode_prompt(value))
            self.assertEqual(ctx.exception.size,size)
            self.assertEqual(ctx.exception.budget,size-1)
        with patch.dict(os.environ,{"KESTREL_PROMPT_ENCODING":"auto","KESTREL_PROMPT_MAX_BYTES":"0"}):
            self.assertEqual(bridge.prompt_budget_bytes(),bridge.MAX_JSON)

    def test_budget_counts_utf8_bytes_not_characters(self):
        text="سلام😀"
        with patch.dict(os.environ,{"KESTREL_PROMPT_MAX_BYTES":str(len(text))}):
            with self.assertRaises(bridge.PromptTooLarge):bridge.check_prompt_budget(text)

    def test_partial_unicode_preserves_prefix_and_budget(self):
        value={"instruction":'Return "content" first.',"protocol":"kestrel-json-v1",
               "request":{"content":'"\\'*200}}
        raw=json.dumps(value,ensure_ascii=False,separators=(",",":"))
        size=len(raw.encode())
        with patch.dict(os.environ,{"KESTREL_PROMPT_ENCODING":"auto","KESTREL_PROMPT_MAX_BYTES":str(size+20)}):
            wire=bridge.encode_prompt(value)
            bridge.check_prompt_budget(wire)
            self.assertEqual(len(wire.encode()),size+20)
            self.assertIn(r'\u0022content\u0022',wire)
            self.assertEqual(bridge.strict_loads(wire),value)
            self.assertNotEqual(wire,raw)
