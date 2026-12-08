import json
import os
import unittest
from unittest.mock import patch

from chatgpt_web2api import json_bridge as bridge
from chatgpt_web2api import stream_guard as guard
from chatgpt_web2api.live_content import ContentStream

BODY={"model":"GPT-6.2-instant","tools":[{"type":"function","function":{
    "name":"lookup","strict":True,"parameters":{"type":"object","properties":{
    "q":{"type":"string"}},"required":["q"],"additionalProperties":False}}}]}


def envelope(arguments, content="visible", name="lookup"):
    return {"content":content,"tool_calls":[{"type":"function","function":{
        "name":name,"arguments":arguments}}]}


class StreamGuardTests(unittest.TestCase):
    def test_outer_trailing_comma_with_content_and_tool(self):
        raw=json.dumps(envelope({"q":"a,} [x]"}),ensure_ascii=False)
        raw=raw[:-1]+",}"
        m,finish=guard.parse_reply(raw,BODY,emitted="vis")
        self.assertEqual(m["content"],"visible")
        self.assertEqual(finish,"tool_calls")
        self.assertEqual(json.loads(m["tool_calls"][0]["function"]["arguments"]),{"q":"a,} [x]"})

    def test_inner_trailing_comma_and_controls(self):
        raw=json.dumps(envelope('{"q":"a\nb\tc",}'))
        m,finish=guard.parse_reply(raw,BODY)
        self.assertEqual(finish,"tool_calls")
        self.assertEqual(json.loads(m["tool_calls"][0]["function"]["arguments"]),{"q":"a\nb\tc"})

    def test_outer_literal_controls_and_frozen_projection(self):
        raw='{"content":"first\nsecond\tthird","tool_calls":[]}'
        p=ContentStream()
        p.emitted+=p.feed('{"content":"first')
        self.assertEqual(p.feed('\nsecond'),"")
        self.assertTrue(p.disabled)
        m,finish=guard.parse_reply(raw,BODY,emitted=p.emitted)
        self.assertEqual(finish,"stop")
        self.assertEqual(p.remaining(m["content"]),"\nsecond\tthird")

    def test_combined_repairs_and_wrapper(self):
        raw=json.dumps(envelope('{"q":"line\nbreak",}'))
        m,finish=guard.parse_reply("<answer>"+raw[:-1]+",}</answer>",BODY)
        self.assertEqual(finish,"tool_calls")
        self.assertEqual(json.loads(m["tool_calls"][0]["function"]["arguments"]),{"q":"line\nbreak"})

    def test_no_semantic_relaxation(self):
        samples=[
            json.dumps(envelope({"q":"a"},name="not_declared"))[:-1]+",}",
            json.dumps(envelope({"q":17}))[:-1]+",}",
            json.dumps(envelope({"q":"a","extra":"b"}))[:-1]+",}",
            json.dumps(envelope('{"q":"a","q":"b",}')),
            '{"content":"a","content":"b","tool_calls":[],}',
            '{"content":"a","tool_calls":[,]}',
            '{"content":"a","tool_calls":[]',
            '{"content":"a","tool_calls":[INVALID]}',
            '{"content":"a","tool_calls":[]} extra',
            '{"content":"a","tool_calls":[],"other":NaN,}',
            json.dumps(envelope('{"q":}')),
            json.dumps(envelope('{"q":"broken\\x"}')),
            json.dumps(envelope('{"q":"a",}'))+json.dumps(envelope({"q":"b"})),
        ]
        for raw in samples:
            with self.subTest(raw=raw),self.assertRaises(bridge.BridgeError):
                guard.parse_reply(raw,BODY)

    def test_choice_prefix_and_budget(self):
        raw=json.dumps(envelope({"q":"a"}))[:-1]+",}"
        with self.assertRaises(bridge.BridgeError):
            guard.parse_reply(raw,{**BODY,"tool_choice":"none"})
        with self.assertRaises(bridge.BridgeError):
            guard.parse_reply(raw,BODY,emitted="unrelated")
        with self.assertRaises(bridge.BridgeError):
            guard.parse_reply('{"content":"'+"\n"*65+'","tool_calls":[]}',BODY)
        with patch.dict(os.environ,{"KESTREL_STREAM_GUARD":"0"}):
            with self.assertRaises(bridge.BridgeError):
                guard.parse_reply(raw,BODY)

    def test_error_kind(self):
        try:
            bridge.parse_reply('{"content":"one" "tool_calls":[]}',BODY)
        except bridge.BridgeError as e:
            self.assertEqual(bridge.parse_error_diagnostics(e)["json_error_kind"],"missing_comma_or_quote")
        else:
            self.fail("expected JSON error")
