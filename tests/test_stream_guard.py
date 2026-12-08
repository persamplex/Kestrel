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

    def test_extra_closing_delimiters_after_complete_envelope(self):
        for suffix in ("}", "}}", "]}", " }\n] ", "}}}}"):
            for wrapper in ("", "answer", "escape"):
                with self.subTest(suffix=suffix,wrapper=wrapper):
                    raw=json.dumps(envelope({"q":"literal } ] }"}))+suffix
                    if wrapper:
                        raw="<"+wrapper+">"+raw+"</"+wrapper+">"
                    m,finish=guard.parse_reply(raw,BODY,emitted="vis")
                    self.assertEqual(finish,"tool_calls")
                    self.assertEqual(m["content"],"visible")
                    self.assertEqual(json.loads(m["tool_calls"][0]["function"]["arguments"]),{"q":"literal } ] }"})

    def test_extra_closing_delimiters_combined_repair(self):
        raw=json.dumps(envelope('{"q":"a",}'))[:-1]+",}]}"
        m,finish=guard.parse_reply(raw,BODY,emitted="visible")
        self.assertEqual(finish,"tool_calls")
        self.assertEqual(json.loads(m["tool_calls"][0]["function"]["arguments"]),{"q":"a"})

    def test_extra_data_never_guesses_or_drops_values(self):
        raw=json.dumps(envelope({"q":"a"}))
        for suffix in ('{}','[]',' null',' true',' 1','"text"',' extra',',}',']x}','}}}}}', ' '*33+'}'):
            with self.subTest(suffix=suffix),self.assertRaises(bridge.BridgeError):
                guard.parse_reply(raw+suffix,BODY)
        for reply,body,emitted in (
            (envelope({"q":"a"},name="unknown"),BODY,""),
            (envelope({"q":1}),BODY,""),
            (envelope({"q":"a"}),{**BODY,"tool_choice":"none"},""),
            (envelope({"q":"a"}),BODY,"different"),
            (envelope('{"q":"a"}}'),BODY,""),
        ):
            with self.subTest(reply=reply),self.assertRaises(bridge.BridgeError):
                guard.parse_reply(json.dumps(reply)+"}}",body,emitted=emitted)
        with self.assertRaises(bridge.BridgeError):
            guard.parse_reply('{"content":"a","content":"b","tool_calls":[]}}}',BODY)

    def test_extra_data_diagnostics_no_raw_suffix(self):
        raw=json.dumps(envelope({"q":"a"}))
        for suffix,kind in (("}}","closing_delimiters"),("sensitive secret","other")):
            with self.assertRaises(bridge.BridgeError) as cm:
                bridge.parse_reply(raw+suffix,BODY)
            d=bridge.parse_error_diagnostics(cm.exception)
            self.assertEqual(d["json_extra_chars"],len(suffix))
            self.assertEqual(d["json_extra_kind"],kind)
            self.assertNotIn("sensitive",json.dumps(d))

    def test_error_kind(self):
        try:
            bridge.parse_reply('{"content":"one" "tool_calls":[]}',BODY)
        except bridge.BridgeError as e:
            self.assertEqual(bridge.parse_error_diagnostics(e)["json_error_kind"],"missing_comma_or_quote")
        else:
            self.fail("expected JSON error")

    def test_single_duplicate_wrapper_opener(self):
        raw=json.dumps(envelope({"q":"literal <answer>"}))
        for tag in ("answer","escape","JSON"):
            wrapped="<<"+tag+">"+raw+"</"+tag+">"
            with self.subTest(tag=tag):
                with self.assertRaises(bridge.BridgeError):
                    bridge.parse_reply(wrapped,BODY)
                msg,finish=guard.parse_reply(wrapped,BODY,emitted="vis")
                self.assertEqual(finish,"tool_calls")
                self.assertEqual(msg["content"],"visible")
                self.assertEqual(json.loads(msg["tool_calls"][0]["function"]["arguments"]),{"q":"literal <answer>"})
                p=ContentStream()
                for char in wrapped:
                    p.emitted+=p.feed(char)
                self.assertEqual(p.emitted,"visible")
                self.assertEqual(p.wrapper,"tagged_json_repair")
                self.assertEqual(p.remaining(msg["content"]),"")
        for bad in ("<<<answer>"+raw+"</answer>","<<answer>"+raw+"</result>",
                    "<<unknown>"+raw+"</unknown>","prefix <<answer>"+raw+"</answer>",
                    "<<answer>"+raw+raw+"</answer>"):
            with self.subTest(bad=bad),self.assertRaises(bridge.BridgeError):
                guard.parse_reply(bad,BODY)
        with patch.dict(os.environ,{"KESTREL_STREAM_GUARD":"0"}):
            wrapped="<<answer>"+raw+"</answer>"
            p=ContentStream()
            self.assertEqual(p.feed(wrapped),"")
            with self.assertRaises(bridge.BridgeError):guard.parse_reply(wrapped,BODY)


    def test_deterministic_json_boundary_repair_preserves_values(self):
        args={"q":'Persian فارسی "quoted" \\\\ literal } ]'}
        raw=json.dumps(envelope(args,content="visible فارسی"),ensure_ascii=False,separators=(",",":"))
        self.assertTrue(raw.endswith("}}]}"))
        for suffix in ("}}}}","}}}]","}}]]"):
            damaged=raw[:-4]+suffix
            with self.subTest(suffix=suffix):
                msg,finish=guard.parse_reply(damaged,BODY,emitted="visible")
                self.assertEqual(finish,"tool_calls")
                self.assertEqual(msg["content"],"visible فارسی")
                self.assertEqual(json.loads(msg["tool_calls"][0]["function"]["arguments"]),args)
        m,finish=guard.parse_reply("<answer>"+raw[:-2]+"} \n}</answer>",BODY,emitted="visible")
        self.assertEqual(m["content"],"visible فارسی")
        self.assertEqual(finish,"tool_calls")

    def test_boundary_repair_never_guesses_values_or_accepts_truncation(self):
        raw=json.dumps(envelope({"q":"a"}),separators=(",",":"))
        for damaged in (raw[:-1],raw[:-2]+"}",raw[:-4]+"]]]]","not JSON "+raw[:-2]+"}}",
                        raw[:-2]+"}} prose",raw[:-2]+"}}{}",
                        '{"content":"a","tool_calls":[}',
                        '{"content":"a","tool_calls":[],"refusal":}',
                        json.dumps(envelope('{"q":"a"]'))):
            with self.subTest(damaged=damaged),self.assertRaises(bridge.BridgeError):
                guard.parse_reply(damaged,BODY)
        for reply,body,prefix in (
            (envelope({"q":"a"},name="unknown"),BODY,""),
            (envelope({"q":1}),BODY,""),
            (envelope({"q":"a"}),{**BODY,"tool_choice":"none"},""),
            (envelope({"q":"a"}),BODY,"different")):
            damaged=json.dumps(reply,separators=(",",":"))[:-2]+"}}"
            with self.assertRaises(bridge.BridgeError):
                guard.parse_reply(damaged,body,emitted=prefix)
        with patch.dict(os.environ,{"KESTREL_DETERMINISTIC_JSON_BOUNDARY_REPAIR":"0"}):
            with self.assertRaises(bridge.BridgeError):
                guard.parse_reply(raw[:-2]+"}}",BODY)

    def test_boundary_repair_diagnostics_are_metadata_only(self):
        raw=json.dumps(envelope({"q":"private fixture"}),separators=(",",":"))[:-2]+"}}"
        with self.assertRaises(bridge.BridgeError) as cm:
            bridge.parse_reply(raw,BODY)
        d=bridge.parse_error_diagnostics(cm.exception)
        self.assertEqual(d["json_error_boundary"],"closing_brace")
        self.assertEqual(d["json_error_remaining_chars"],2)
        self.assertTrue(d["json_error_closing_suffix"])
        self.assertNotIn("private fixture",json.dumps(d))
        obj,edits=guard.repair_mismatched_json_closing_boundary(raw,cm.exception.__cause__)
        self.assertEqual(edits,{"mismatched_closing_delimiter":1})
        self.assertEqual(obj,envelope({"q":"private fixture"}))


    def test_exact_redundant_quote_brace_suffix(self):
        args={"q":'quoted "value" فارسی }'}
        obj=envelope(args,content="visible فارسی")
        raw=json.dumps(obj,ensure_ascii=False,separators=(",",":"))+'"}'
        for wrapped in (raw,"<answer>"+raw+"</answer>","<escape>"+raw+"</escape>"):
            msg,finish=guard.parse_reply(wrapped,BODY,emitted="visible")
            self.assertEqual(finish,"tool_calls")
            self.assertEqual(msg["content"],obj["content"])
            self.assertEqual(json.loads(msg["tool_calls"][0]["function"]["arguments"]),args)
        with self.assertRaises(bridge.BridgeError) as cm:
            bridge.parse_reply(raw,BODY)
        candidate,edits=guard.repair_redundant_json_quote_brace_suffix(raw,cm.exception.__cause__)
        self.assertEqual(candidate,obj)
        self.assertEqual(edits,{"redundant_quote_brace_suffix":2})

    def test_quote_brace_repair_does_not_discard_values_or_invalid_calls(self):
        raw=json.dumps(envelope({"q":"fixture"}),separators=(",",":"))
        for suffix in ('"','"}"','"}{}','"}x','" }','"} }','"text"}','"}"other"'):
            with self.subTest(suffix=suffix),self.assertRaises(bridge.BridgeError):
                guard.parse_reply(raw+suffix,BODY)
        for obj,body,emitted in (
            (envelope({"q":"a"},name="unknown"),BODY,""),
            (envelope({"q":1}),BODY,""),
            (envelope({"q":"a"}),{**BODY,"tool_choice":"none"},""),
            (envelope({"q":"a"}),BODY,"different"),
            (envelope('{"q":"fixture"}"}'),BODY,""),
            ({"content":"visible"},BODY,""),
            ({**envelope({"q":"a"}),"unknown":True},BODY,"")):
            with self.subTest(obj=obj),self.assertRaises(bridge.BridgeError):
                guard.parse_reply(json.dumps(obj)+'"}',body,emitted=emitted)
        with patch.dict(os.environ,{"KESTREL_DETERMINISTIC_JSON_BOUNDARY_REPAIR":"0"}):
            with self.assertRaises(bridge.BridgeError):guard.parse_reply(raw+'"}',BODY)
        with self.assertRaises(bridge.BridgeError):
            guard.parse_reply('{"content":"a","content":"b","tool_calls":[]}"}',BODY)
