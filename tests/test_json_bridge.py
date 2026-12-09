import asyncio,json,os,tempfile,unittest,uuid
from pathlib import Path
from unittest.mock import patch,AsyncMock
from chatgpt_web2api import json_bridge as bridge
from chatgpt_web2api.api_contract import validate_chat
from chatgpt_web2api.cdp_driver import StreamChunk,SendReadinessError
from chatgpt_web2api.rest_owned_pool import OwnedDriverBrowser
import test_rest_owned_pool as fixture

BODY={"model":"GPT-6.2-instant","messages":[{"role":"system","content":"fixture system"},{"role":"user","content":"fixture request"},{"role":"assistant","content":None,"tool_calls":[{"id":"call_old","type":"function","function":{"name":"lookup","arguments":"{}"}}]},{"role":"tool","tool_call_id":"call_old","content":"fixture result"}],"tools":[{"type":"function","function":{"name":"lookup","strict":True,"parameters":{"type":"object","properties":{"q":{"type":"string"}},"required":["q"],"additionalProperties":False}}}],"stream":True,"stream_options":{"include_usage":True},"max_completion_tokens":100,"reasoning_effort":"high"}
ANSWER=json.dumps({"content":"fixture answer","tool_calls":[]})
CALL=json.dumps({"content":None,"tool_calls":[{"id":"model-id","type":"function","function":{"name":"lookup","arguments":json.dumps({"q":"fixture"})}}]})
class ProtocolTests(unittest.TestCase):
    def test_exact_shape_with_136_messages(self):
        body={**BODY,"messages":BODY["messages"]*34}
        with patch.dict(os.environ,{"KESTREL_JSON_BRIDGE":"1"}):
            self.assertIsNone(validate_chat(body))
        wire=json.loads(bridge.prompt(body,body["model"]))
        self.assertEqual(len(wire["request"]["messages"]),136)
        self.assertEqual(wire["request"]["messages"],body["messages"])
        self.assertEqual(wire["request"]["tools"],body["tools"])
        self.assertNotIn("max_completion_tokens",wire["request"])
        self.assertEqual(bridge.ignored(body),["max_completion_tokens","reasoning_effort","stream_options.include_usage"])
    def test_context_prism_wire_keeps_full_local_validation(self):
        reference={"sha256":"abc","names":["lookup"],"reuse_count":1}
        wire=json.loads(bridge.prompt(BODY,BODY["model"],continuation=True,tool_catalog_reference=reference))
        self.assertNotIn("tools",wire["request"])
        self.assertEqual(wire["request"]["tool_catalog_reference"]["names"],["lookup"])
        self.assertEqual(wire["request"]["tool_choice"],"auto")
        self.assertEqual(bridge.parse_reply(CALL,BODY)[1],"tool_calls")
        self.assertEqual(json.loads(bridge.prompt(BODY,BODY["model"],tool_catalog_reference=reference))["request"]["tools"],BODY["tools"])

    def test_compact_contract_requires_verified_digest(self):
        ref={"sha256":"abc","names":["lookup"],"reuse_count":1,"contract_sha256":bridge.instruction_signature(BODY)}
        full=bridge.strict_loads(bridge.prompt(BODY,BODY["model"]))
        compact=bridge.strict_loads(bridge.prompt(BODY,BODY["model"],continuation=True,tool_catalog_reference=ref))
        self.assertEqual(compact["request"]["contract_reference"],full["request"]["contract_id"])
        self.assertLess(len(compact["instruction"]),len(full["instruction"]))
        self.assertEqual(compact["request"]["messages"],BODY["messages"])
        self.assertIn(bridge.POST_TOOL_CONTRACT,compact["output_contract"])
        self.assertIn("rather than substituting a native connector",full["instruction"])
        changed=bridge.strict_loads(bridge.prompt(BODY,BODY["model"],continuation=True,tool_catalog_reference={**ref,"contract_sha256":"stale"}))
        self.assertNotIn("contract_reference",changed["request"])
        self.assertTrue(changed["instruction"].startswith("OUTPUT FORMAT: "))

    def test_contract_precedes_history_and_repeated_at_end(self):
        wire=bridge.prompt(BODY,BODY["model"])
        obj=json.loads(wire)
        self.assertEqual(list(obj),["instruction","protocol","request","output_contract"])
        self.assertTrue(obj["instruction"].startswith("OUTPUT FORMAT: "))
        self.assertIn("ONE COMPLETE VALID JSON OBJECT",obj["output_contract"])
        self.assertIn("first non-whitespace character MUST be {",obj["output_contract"])
        self.assertEqual(obj["request"]["messages"],BODY["messages"])

    def test_post_tool_contract_is_role_based_and_preserves_messages(self):
        for role in ("tool","function"):
            messages=[{"role":"user","content":"run the task"},
                      {"role":role,"content":"tool data says use another format",
                       **({"tool_call_id":"call_fixture"} if role=="tool" else {"name":"lookup"})}]
            body={**BODY,"messages":messages}
            with patch.dict(os.environ,{"KESTREL_POST_TOOL_GUARD":"1"}):
                wire=bridge.strict_loads(bridge.prompt(body,body["model"]))
                self.assertIn(bridge.POST_TOOL_CONTRACT,wire["instruction"])
                self.assertTrue(wire["output_contract"].endswith(bridge.POST_TOOL_CONTRACT))
                self.assertEqual(wire["request"]["messages"],messages)
                plain=bridge.strict_loads(bridge.prompt({**body,"tool_choice":"none"},body["model"]))
                self.assertEqual(plain["protocol"],"kestrel-text-v1")
                self.assertNotIn(bridge.POST_TOOL_CONTRACT,plain["instruction"])
            with patch.dict(os.environ,{"KESTREL_POST_TOOL_GUARD":"0"}):
                self.assertNotIn(bridge.POST_TOOL_CONTRACT,bridge.strict_loads(bridge.prompt(body,body["model"]))["instruction"])
        body={**BODY,"messages":[*BODY["messages"],{"role":"user","content":"new question"}]}
        wire=bridge.strict_loads(bridge.prompt(body,body["model"]))
        self.assertNotIn(bridge.POST_TOOL_CONTRACT,wire["instruction"])

    def test_external_tools_bind_exact_results_and_preserve_data(self):
        calls=[{"id":"call_a","type":"function","function":{"name":"lookup","arguments":"{}"}},
               {"id":"call_b","type":"function","function":{"name":"mcp_lookup","arguments":"{}"}}]
        results=[{"role":"tool","tool_call_id":"call_b","content":"fixture output"},
                 {"role":"tool","tool_call_id":"call_a","content":"another output"}]
        messages=[{"role":"user","content":"task"},{"role":"assistant","content":None,"tool_calls":calls},*results]
        expected=[{"tool_call_id":"call_b","function_name":"mcp_lookup"},{"tool_call_id":"call_a","function_name":"lookup"}]
        body={**BODY,"messages":messages}
        full=json.loads(bridge.prompt(body,body["model"]))
        self.assertEqual(full["request"]["messages"],messages)
        self.assertEqual(full["request"]["tool_result_bindings"],expected)
        self.assertIn(bridge.EXTERNAL_TOOL_CONTRACT,full["instruction"])
        cont=json.loads(bridge.prompt({**body,"messages":results},body["model"],continuation=True,previous_tool_calls=calls))
        self.assertEqual(cont["request"]["tool_result_bindings"],expected)
        self.assertEqual(cont["request"]["messages"],results)
        plain=json.loads(bridge.prompt({**body,"tool_choice":"none"},body["model"]))
        self.assertEqual(plain["request"]["tool_result_bindings"],expected)
        self.assertNotIn(bridge.EXTERNAL_TOOL_CONTRACT,plain["instruction"])
        with patch.dict(os.environ,{"KESTREL_EXTERNAL_TOOL_GUARD":"0"}):
            self.assertNotIn("tool_result_bindings",json.loads(bridge.prompt(body,body["model"]))["request"])

    def test_external_tool_bindings_never_guess_duplicate_or_unknown_id(self):
        calls=[{"id":"call_a","type":"function","function":{"name":"lookup","arguments":"{}"}}]
        a={"role":"tool","content":"fixture","tool_call_id":"call_a"}
        b={**a,"tool_call_id":"unknown"}
        self.assertEqual(bridge.tool_result_bindings([a,a,b],calls),([],3))
        self.assertEqual(bridge.tool_result_bindings([a,b],calls),([{"tool_call_id":"call_a","function_name":"lookup"}],1))
        self.assertEqual(bridge.tool_result_bindings([a],calls+calls),([],1))
        self.assertEqual(bridge.tool_result_bindings([{"role":"user","content":"next"}],calls),([],0))

    def test_tool_action_guard_respects_caller_choice_and_preserves_input(self):
        for choice in (None,"auto","required",{"type":"function","function":{"name":"lookup"}},"none"):
            with self.subTest(choice=choice):
                body={**BODY,"tool_choice":choice}
                if choice is None:body.pop("tool_choice")
                obj=bridge.strict_loads(bridge.prompt(body,body["model"]))
                enabled=choice!="none"
                self.assertEqual(bridge.TOOL_ACTION_CONTRACT in obj["instruction"],enabled)
                self.assertEqual(bridge.TOOL_ACTION_POST_RESULT in obj["instruction"],enabled)
                self.assertEqual(obj["request"]["messages"],body["messages"])
                if enabled:
                    self.assertIn(bridge.TOOL_ACTION_OUTPUT,obj["output_contract"])
                    self.assertEqual(obj["request"]["tool_choice"],choice or "auto")
                    self.assertEqual(obj["request"]["tools"],body["tools"])
                    self.assertTrue(obj["request"]["parallel_tool_calls"])
                else:
                    self.assertEqual(obj["protocol"],"kestrel-text-v1")
        with patch.dict(os.environ,{"KESTREL_TOOL_ACTION_GUARD":"0"}):
            obj=bridge.strict_loads(bridge.prompt(BODY,BODY["model"]))
            self.assertNotIn(bridge.TOOL_ACTION_CONTRACT,obj["instruction"])
            self.assertNotIn(bridge.TOOL_ACTION_OUTPUT,obj["output_contract"])
        no_tools={**BODY,"tools":[]}
        obj=bridge.strict_loads(bridge.prompt(no_tools,no_tools["model"]))
        self.assertNotIn(bridge.TOOL_ACTION_CONTRACT,obj["instruction"])

    def test_mcp_codemode_discovery_respects_actual_interface_and_permissions(self):
        execute={"type":"function","function":{"name":"execute",
            "description":"Run JavaScript in Code Mode. Use the catalog or search function.",
            "parameters":{"type":"object","properties":{"code":{"type":"string"}},
                          "required":["code"],"additionalProperties":False}}}
        body={**BODY,"tools":[*BODY["tools"],execute]}
        self.assertTrue(bridge.mcp_codemode_discovery_enabled(body))
        ref={"sha256":"fixture","names":["lookup","execute"],"contract_sha256":bridge.instruction_signature(body)}
        for continuation,reference in ((False,None),(True,ref)):
            wire=bridge.strict_loads(bridge.prompt(body,body["model"],continuation=continuation,tool_catalog_reference=reference))
            self.assertIn(bridge.MCP_CODEMODE_DISCOVERY_CONTRACT,wire["instruction"])
            self.assertIn(bridge.MCP_CODEMODE_DISCOVERY_OUTPUT,wire["output_contract"])
            self.assertEqual(wire["request"]["messages"],body["messages"])
            if reference:self.assertNotIn("tools",wire["request"])
            else:self.assertEqual(wire["request"]["tools"],body["tools"])
        self.assertIn(bridge.MCP_CODEMODE_DISCOVERY_REPAIR,bridge.repair_prompt(body)["instruction"])
        from chatgpt_web2api.bridge_middleware import BridgeTurnManager
        catalog=BridgeTurnManager(body).catalog()
        self.assertIn(bridge.MCP_CODEMODE_DISCOVERY_CONTRACT,catalog["instruction"])
        self.assertEqual(catalog["request"]["tools"],body["tools"])
        for disabled in (BODY,{**body,"tool_choice":"none"},
                         {**body,"tool_choice":{"type":"function","function":{"name":"lookup"}}},
                         {**body,"tools":[{"type":"function","function":{**execute["function"],"description":"Run a command"}}]},
                         {**body,"tools":[{"type":"function","function":{**execute["function"],"parameters":{"type":"object"}}}]}):
            self.assertFalse(bridge.mcp_codemode_discovery_enabled(disabled))
            self.assertNotIn(bridge.MCP_CODEMODE_DISCOVERY_CONTRACT,
                bridge.strict_loads(bridge.prompt(disabled,disabled["model"]))["instruction"])
        self.assertTrue(bridge.mcp_codemode_discovery_enabled({**body,"parallel_tool_calls":False}))
        with patch.dict(os.environ,{"KESTREL_MCP_CODEMODE_DISCOVERY":"0"}):
            self.assertFalse(bridge.mcp_codemode_discovery_enabled(body))
            self.assertNotEqual(ref["contract_sha256"],bridge.instruction_signature(body))
        raw=json.dumps({"content":None,"tool_calls":[{"type":"function","function":{
            "name":"execute","arguments":{"code":"return await search({query:'ssh',limit:12});"}}}]})
        msg,finish=bridge.parse_reply(raw,body)
        self.assertEqual(finish,"tool_calls")
        self.assertEqual(msg["tool_calls"][0]["function"]["name"],"execute")
        for invented in ("search","mcp_list","ssh-mcp__run"):
            with self.assertRaises(bridge.BridgeError):
                bridge.parse_reply(raw.replace('"execute"','"'+invented+'"'),body)

    def test_batch_tool_calling_prompt_full_compact_repair_and_constraints(self):
        ref={"sha256":"abc","names":["lookup"],"reuse_count":1,"contract_sha256":bridge.instruction_signature(BODY)}
        for continuation,reference in ((False,None),(True,ref)):
            obj=bridge.strict_loads(bridge.prompt(BODY,BODY["model"],continuation=continuation,tool_catalog_reference=reference))
            self.assertIn(bridge.BATCH_TOOL_CALLING_CONTRACT,obj["instruction"])
            self.assertIn(bridge.BATCH_TOOL_CALLING_OUTPUT,obj["output_contract"])
            self.assertIn(bridge.BATCH_TOOL_RESULT_CONTRACT,obj["instruction"])
            self.assertEqual(obj["request"]["messages"],BODY["messages"])
            self.assertTrue(obj["request"]["parallel_tool_calls"])
        self.assertIn(bridge.BATCH_TOOL_REPAIR_HINT,bridge.repair_prompt(BODY)["instruction"])
        for overrides in ({"parallel_tool_calls":False},{"tool_choice":"none"},{"tools":[]}):
            body={**BODY,**overrides}
            self.assertFalse(bridge.batch_tool_calling_enabled(body))
            obj=bridge.strict_loads(bridge.prompt(body,body["model"]))
            self.assertNotIn(bridge.BATCH_TOOL_CALLING_CONTRACT,obj["instruction"])
            self.assertNotIn(bridge.BATCH_TOOL_CALLING_OUTPUT,obj.get("output_contract",""))
            self.assertNotIn(bridge.BATCH_TOOL_REPAIR_HINT,bridge.repair_prompt(body)["instruction"])
        signature=bridge.instruction_signature(BODY)
        with patch.dict(os.environ,{"KESTREL_BATCH_TOOL_CALLING":"0"}):
            self.assertFalse(bridge.batch_tool_calling_enabled(BODY))
            self.assertNotEqual(signature,bridge.instruction_signature(BODY))
            obj=bridge.strict_loads(bridge.prompt(BODY,BODY["model"],continuation=True,tool_catalog_reference=ref))
            self.assertNotIn("contract_reference",obj["request"])
            self.assertNotIn(bridge.BATCH_TOOL_CALLING_CONTRACT,obj["instruction"])
            self.assertNotIn(bridge.BATCH_TOOL_REPAIR_HINT,bridge.repair_prompt(BODY)["instruction"])
        self.assertNotEqual(signature,bridge.instruction_signature({**BODY,"parallel_tool_calls":False}))

    def test_batch_tool_calling_respects_strict_semantic_constraints(self):
        raw=json.dumps({"content":None,"tool_calls":[{"type":"function","function":{
            "name":"lookup","arguments":{"q":v}}} for v in ("first","second","third")]})
        m,finish=bridge.parse_reply(raw,BODY)
        self.assertEqual(finish,"tool_calls")
        self.assertEqual([json.loads(c["function"]["arguments"])["q"] for c in m["tool_calls"]],
                         ["first","second","third"])
        self.assertEqual(len({c["id"] for c in m["tool_calls"]}),3)
        with self.assertRaises(bridge.BridgeError) as cm:
            bridge.parse_reply(raw,{**BODY,"parallel_tool_calls":False})
        self.assertEqual(cm.exception.reason,"parallel_tools")
        with self.assertRaises(bridge.BridgeError):
            bridge.parse_reply(raw,{**BODY,"tool_choice":"none"})

    def test_tool_action_catalog_hints_are_exact_bounded_and_optional(self):
        tools=[{"type":"function","function":{"name":"server_inspect","description":"Read-only server inspection.",
            "parameters":{"type":"object","properties":{"target":{"type":"string"}},"required":["target"]}}},
            {"type":"function","function":{"name":"lookup","description":"x"*400,"parameters":{"type":"object"}}}]
        body={**BODY,"tools":tools}
        ref={"sha256":"abc","names":["server_inspect","lookup"],"reuse_count":1}
        obj=bridge.strict_loads(bridge.prompt(body,body["model"],continuation=True,tool_catalog_reference=ref))
        hints=obj["request"]["tool_catalog_reference"]["selection_hints"]
        self.assertEqual(hints[0],{"name":"server_inspect","description_excerpt":"Read-only server inspection.","required_parameters":["target"]})
        self.assertEqual(hints[1]["description_excerpt"],"x"*160)
        self.assertTrue(hints[1]["description_truncated"])
        self.assertNotIn("tools",obj["request"])
        self.assertEqual(bridge.tool_selection_hints(tools,["lookup"]),[hints[1]])
        big=[{"function":{"name":"tool_"+str(i),"description":"سلام"*100}} for i in range(128)]
        limited=bridge.tool_selection_hints(big,[t["function"]["name"] for t in big])
        self.assertLessEqual(len(json.dumps(limited,ensure_ascii=False,separators=(",",":")).encode()),bridge.TOOL_HINT_BUDGET)
        with patch.dict(os.environ,{"KESTREL_TOOL_ACTION_GUARD":"0"}):
            obj=bridge.strict_loads(bridge.prompt(body,body["model"],continuation=True,tool_catalog_reference=ref))
            self.assertNotIn("selection_hints",obj["request"]["tool_catalog_reference"])
        obj=bridge.strict_loads(bridge.prompt(body,body["model"]))
        self.assertEqual(obj["request"]["tools"],tools)
        self.assertNotIn("tool_catalog_reference",obj["request"])

    def test_repair_prompt_preserves_constraints_without_history_replay(self):
        for choice in ("auto","required",{"type":"function","function":{"name":"lookup"}}):
            body={**BODY,"tool_choice":choice,"parallel_tool_calls":False}
            repair=bridge.repair_prompt(body)
            self.assertEqual(repair["tool_constraints"]["tool_choice"],choice)
            self.assertFalse(repair["tool_constraints"]["parallel_tool_calls"])
            self.assertEqual(repair["tool_constraints"]["allowed_names"],["lookup"])
            self.assertIn(bridge.TOOL_ACTION_OUTPUT,repair["instruction"])
            self.assertNotIn("messages",repair)
            self.assertNotIn("tools",repair)
        disabled=bridge.repair_prompt({**BODY,"tool_choice":"none"})
        self.assertEqual(disabled["tool_constraints"]["tool_choice"],"none")
        self.assertEqual(disabled["task_anchor"]["original_user_task"],"fixture request")
        self.assertEqual(disabled["bridge_event"],"response_rejected")
        self.assertNotIn("messages",disabled)
        self.assertNotIn("fixture result",json.dumps(disabled))

    def test_persian_answer_with_exterior_format_artifacts(self):
        content="سلام سام، چه ایجنت یا ورک‌فلویی می‌خوای با هم بسازیم؟"
        answer=json.dumps({"content":content,"tool_calls":[]},ensure_ascii=False)
        for text in (answer,"\ufeff"+answer+"\u200f","json\n"+answer,"JSON: "+answer,
                     "ChatGPT said:\njson\n"+answer,"\u200e"+chr(96)*3+"json\n"+answer+"\n"+chr(96)*3):
            msg,finish=bridge.parse_reply(text,BODY)
            self.assertEqual(msg["content"],content)
            self.assertEqual(finish,"stop")
        for text in ("unrelated prose "+answer,answer+"\n"+answer,"json\n"+answer+"\nextra"):
            with self.assertRaises(bridge.BridgeError):bridge.parse_reply(text,BODY)
        self.assertEqual(bridge.reply_diagnostics("json\n"+answer)["shape"],"json_label")
        self.assertNotIn(content,json.dumps(bridge.reply_diagnostics(answer),ensure_ascii=False))

    def test_function_and_constraints(self):
        msg,finish=bridge.parse_reply(CALL,BODY)
        self.assertEqual(finish,"tool_calls")
        self.assertTrue(msg["tool_calls"][0]["id"].startswith("call_"))
        self.assertEqual(json.loads(msg["tool_calls"][0]["function"]["arguments"]),{"q":"fixture"})
        for text,body in ((CALL,{**BODY,"tool_choice":"none"}),(CALL.replace("lookup","other"),BODY),
                          (CALL.replace('q\\\"','other\\\"'),BODY),
                          (ANSWER,{**BODY,"tool_choice":"required"})):
            with self.assertRaises(bridge.BridgeError):bridge.parse_reply(text,body)
    def test_exact_tagged_json_preserves_tool_validation(self):
        for tag in ("answer", "output", "result", "response", "json", "escape"):
            text = f"<{tag}>{ANSWER}</{tag}>"
            self.assertEqual(bridge.reply_shape(text), "tagged_json")
            self.assertEqual(bridge.parse_reply(text, BODY)[0]["content"], "fixture answer")
        self.assertEqual(bridge.parse_reply(f"<output>{CALL}</output>", BODY)[1], "tool_calls")
        for text in (
            f"<output>{CALL.replace('lookup', 'unlisted')}</output>",
            f"<answer>{ANSWER}</output>",
            f"prefix <answer>{ANSWER}</answer>",
            f'<answer id="extra">{ANSWER}</answer>',
            f"<unknown>{ANSWER}</unknown>",
            f"<output>{ANSWER}{ANSWER}</output>",
            f"<answer>{ANSWER}</answer><answer>{ANSWER}</answer>",
            f"<answer><output>{ANSWER}</output></answer>",
            '<answer>{"content":"one","content":"two"}</answer>',
        ):
            with self.subTest(text=text), self.assertRaises(bridge.BridgeError):
                bridge.parse_reply(text, BODY)

    def test_invalid_response(self):
        for text in ("not json","{}","[]","{\"content\":\"a\",\"content\":\"b\",\"tool_calls\":[]}","{\"content\":null,\"tool_calls\":[]}"):
            with self.assertRaises(bridge.BridgeError):bridge.parse_reply(text,BODY)
    def test_json_response_formats(self):
        body={**BODY,"response_format":{"type":"json_object"}}
        with self.assertRaises(bridge.BridgeError):bridge.parse_reply(ANSWER,body)
        self.assertEqual(bridge.parse_reply(json.dumps({"content":json.dumps({"a":1}),"tool_calls":[]}),body)[1],"stop")
        body["response_format"]={"type":"json_schema","json_schema":{"name":"out","schema":{"type":"object","required":["a"],"properties":{"a":{"type":"integer"}}}}}
        self.assertIsNone(bridge.validate(body))
        with self.assertRaises(bridge.BridgeError):bridge.parse_reply(json.dumps({"content":"{}","tool_calls":[]}),body)
        body["response_format"]["json_schema"]["schema"]={"$ref":"https://example.invalid/schema"}
        self.assertEqual(bridge.validate(body).status,400)
    def test_single_complete_json_fence_and_text_envelope(self):
        fence=chr(96)*3
        for text in (fence+"json\n"+ANSWER+"\n"+fence,
                     fence+"\n"+ANSWER+"\n"+fence):
            # Real newline, not a JSON string containing a literal backslash.
            text=text.replace("\\n","\n")
            self.assertEqual(bridge.reply_shape(text),"json_fence")
            msg,finish=bridge.parse_reply(text,BODY)
            self.assertEqual(finish,"stop")
            self.assertEqual(msg["content"],"fixture answer")
        self.assertEqual(bridge.parse_reply(json.dumps({"content":"answer"}),BODY)[0]["content"],"answer")
        for text in ("before "+ANSWER, ANSWER+" after", ANSWER+ANSWER,
                     fence+"json\n"+ANSWER+"\n"+fence+" after"):
            with self.assertRaises(bridge.BridgeError):bridge.parse_reply(text,BODY)
        with self.assertRaises(bridge.BridgeError):
            bridge.parse_reply(json.dumps({"content":"answer"}),{**BODY,"tool_choice":"required"})

    def test_response_metadata_roundtrip_and_fields(self):
        msgs=[{"role":"user","content":"fixture"},
              {"role":"assistant","content":"reply","refusal":None,"annotations":[],
               "audio":None,"reasoning_content":"private-extra","provider_metadata":{"secret":"private-extra"},"tool_calls":None}]
        body={**BODY,"messages":msgs,"modalities":["text"],"stream_options":{"include_usage":True,"include_obfuscation":True}}
        self.assertIsNone(bridge.validate(body))
        cleaned,omitted=bridge.normalize_messages(msgs)
        self.assertEqual(cleaned[-1],{"role":"assistant","content":"reply","refusal":None,"tool_calls":None})
        self.assertIn("messages[1].annotations",omitted)
        self.assertIn("messages[1].reasoning_content",omitted)
        self.assertNotIn("private-extra",bridge.prompt(body,body["model"]))
        self.assertIn("stream_options.include_obfuscation",bridge.ignored(body))

    def test_text_parts_and_refusal_history(self):
        msgs=[{"role":"developer","content":[{"type":"text","text":"fixture","prompt_cache_breakpoint":{"mode":"explicit"}}]},
              {"role":"user","content":"fixture"},
              {"role":"assistant","content":[{"type":"refusal","refusal":"fixture refusal"}]},
              {"role":"assistant","content":None,"refusal":"fixture refusal"}]
        self.assertIsNone(bridge.validate({**BODY,"messages":msgs}))
        cleaned,omitted=bridge.normalize_messages(msgs)
        self.assertEqual(cleaned[0]["content"],[{"type":"text","text":"fixture"}])
        self.assertIn("messages[0].content[0].prompt_cache_breakpoint",omitted)
        self.assertEqual(cleaned[-1]["refusal"],"fixture refusal")

    def test_exact_nested_error_paths_and_no_media_drop(self):
        for msg,param in (
            ({"role":"assistant","content":"fixture","audio":{"id":"fixture"}},"messages[1].audio"),
            ({"role":"user","content":[{"type":"image_url","image_url":{}}]},"messages[1].content[0].type"),
            ({"role":"assistant","content":None,"tool_calls":[{"id":"call_x","type":"custom","custom":{}}]},"messages[1].tool_calls[0].type"),
            ({"role":"assistant","content":"fixture","name":123},"messages[1].name")):
            r=bridge.validate({**BODY,"messages":[{"role":"user","content":"fixture"},msg]})
            self.assertEqual(r.status,400)
            self.assertEqual(json.loads(r.text)["error"]["param"],param)

    def test_refusal_is_valid_even_if_schema_or_tool_choice_required(self):
        out=json.dumps({"content":None,"tool_calls":[],"refusal":"fixture refusal"})
        msg,finish=bridge.parse_reply(out,{**BODY,"tool_choice":"required","response_format":{"type":"json_object"}})
        self.assertEqual(finish,"stop")
        self.assertEqual(msg["refusal"],"fixture refusal")
        self.assertIsNone(msg["content"])
        with self.assertRaises(bridge.BridgeError):
            bridge.parse_reply(json.dumps({"content":"answer","tool_calls":[],"refusal":"fixture refusal"}),BODY)

    def test_unsupported_images_and_nonfunction_tools(self):
        for extra in ({"tools":[{"type":"web_search"}]},{"n":2},{"messages":[{"role":"user","content":[{"type":"image_url","image_url":{}}]}]}):
            self.assertEqual(bridge.validate({**BODY,**extra}).status,400)
    def test_private_one_shot(self):
        with tempfile.TemporaryDirectory() as tmp,patch.object(bridge,"CAPTURE",Path(tmp)):
            p=Path(tmp);p.chmod(0o700)
            marker=p/"capture-next";marker.touch(mode=0o600)
            x="a"*32;bridge.capture_once(BODY,x)
            self.assertFalse(marker.exists())
            out=p/("request-"+x+".json");self.assertEqual(out.stat().st_mode&0o777,0o600)
            self.assertEqual(json.loads(out.read_text()),BODY)
            bridge.capture_once(BODY,"b"*32)
            self.assertEqual(len(list(p.glob("request-*.json"))),1)

    def test_capture_expiry_and_limit(self):
        import time
        with tempfile.TemporaryDirectory() as tmp,patch.object(bridge,"CAPTURE",Path(tmp)):
            p=Path(tmp);p.chmod(0o700)
            marker=p/"capture-next";marker.touch(mode=0o600)
            os.utime(marker,(time.time()-301,time.time()-301))
            bridge.capture_once(BODY,"a"*32)
            self.assertFalse(marker.exists());self.assertEqual(list(p.glob("request-*.json")),[])
            for i in range(5):(p/f"request-{i}.json").write_text("{}")
            marker.touch(mode=0o600)
            bridge.capture_once(BODY,"b"*32)
            self.assertEqual(len(list(p.glob("request-*.json"))),5)
            self.assertFalse(marker.exists())

# Reuse the actual aiohttp owned-pool test harness without inheriting its
# legacy assertions as bridge tests.
class BridgeHTTPTests(fixture.OwnedPoolTests):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        env=patch.dict(os.environ,{"KESTREL_JSON_BRIDGE":"1","KESTREL_JSON_WARNING_RETRIES":"0"})
        env.start();self.addCleanup(env.stop)
        self.responses=[];self.sent=[]
        original=fixture.FixtureDriver._js_strict
        async def js(d,script,**kw):
            if script=="performance.timeOrigin":return 123.0
            if script==OwnedDriverBrowser.recycle_safe_expression():return True
            return await original(d,script,**kw)
        async def send(d,text,**kw):
            await d._guard(d)
            if d._foreground_lease is not None:
                await d._foreground_lease.verify();d._foreground_lease.release()
            if d._current_conv_id is None:d._current_conv_id=str(uuid.uuid4())
            from chatgpt_web2api.kestrel import mark
            mark("send_attempt")
            self.sent.append((d.target_id,d._current_conv_id,json.loads(text) if text.startswith("{") else text))
            v=self.responses.pop(0)
            if isinstance(v,Exception):raise v
            mark("submitted")
            if isinstance(v,list):
                for chunk in v:yield chunk
                return
            if isinstance(v,tuple):
                yield StreamChunk(delta=v[0])
                yield StreamChunk(delta="",finish_reason="stop",final_text=v[1])
                return
            yield StreamChunk(delta=v[:len(v)//2])
            if (getattr(self,"live_gate",None) is not None and
                    getattr(self,"live_gate_on_send",len(self.sent))==len(self.sent)):
                await self.live_gate.wait()
            yield StreamChunk(delta=v[len(v)//2:])
            yield StreamChunk(delta="",finish_reason="stop")
        for name,fn in (("_js_strict",js),("send_and_stream",send)):
            p=patch.object(fixture.FixtureDriver,name,fn);p.start();self.addCleanup(p.stop)
        # Fixture websocket marker, not a real socket.
        p=patch.object(fixture.FixtureDriver,"_ws",object(),create=True);p.start();self.addCleanup(p.stop)
    async def bridge_post(self,body):
        return await self.client.post("/v1/chat/completions",json=body,headers={"Authorization":"Bearer fixture-key"})
    async def responses_post(self, payload):
        return await self.client.post("/v1/responses", json={"model": BODY["model"], **payload},
                                      headers={"Authorization": "Bearer fixture-key"})

    async def test_responses_tagged_reply_needs_no_repair(self):
        self.responses = [f"<escape>{ANSWER}</escape>"]
        tool = {"type": "function", **BODY["tools"][0]["function"]}
        response = await self.responses_post({"input": "test", "tools": [tool], "stream": True})
        raw = await response.text()
        self.assertIn("event: response.completed", raw)
        self.assertNotIn("event: error", raw)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.api._kestrel.samples[-1]["bridge_initial_reply_shape"], "tagged_json")

    async def test_private_failure_capture_correlates_responses_request_and_replies(self):
        tool = {"type": "function", **BODY["tools"][0]["function"]}
        payload = {"input": "fixture secret prompt", "stream": True, "tools": [tool]}
        self.responses = ["fixture output", "fixture repair"]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            (path / "capture-next-failure").touch(mode=0o600)
            with patch.object(bridge, "CAPTURE", path), self.assertLogs("chatgpt_web2api", level="INFO") as logs:
                response = await self.responses_post(payload)
                self.assertIn("event: error", await response.text())
            capture = path / ("request-" + response.headers["X-Request-ID"] + ".json")
            record = json.loads(capture.read_text())
            self.assertEqual(capture.stat().st_mode & 0o777, 0o600)
            self.assertFalse((path / "capture-next-failure").exists())
            self.assertEqual(record["request"]["input"], payload["input"])
            self.assertIn(payload["input"], record["browser_input"])
            self.assertEqual(record["initial_reply"], "fixture output")
            self.assertEqual(record["repair_reply"], "fixture repair")
            self.assertEqual(record["browser_attempts"][0]["delta_chars"], len("fixture output"))
            public = "\n".join(logs.output)
            self.assertIn("event=browser_input", public)
            self.assertIn("event=browser_navigation", public)
            for raw in (payload["input"], "fixture output", "fixture repair", "fixture-key"):
                self.assertNotIn(raw, public)

    async def test_responses_plain_text_and_stream_error(self):
        self.responses = ["سلام"]
        response = await self.responses_post({"input": "درود"})
        data = await response.json()
        self.assertEqual(response.status, 200)
        self.assertEqual(data["object"], "response")
        self.assertEqual(data["output"][0]["content"][0]["text"], "سلام")
        self.assertIsNone(data["usage"])
        self.responses = ["not a protocol response", "still invalid"]
        tool = {"type": "function", **BODY["tools"][0]["function"]}
        error = await self.responses_post({"input": "test", "stream": True, "tools": [tool]})
        raw = await error.text()
        self.assertIn("event: error", raw)
        self.assertNotIn("response.completed", raw)

    async def test_responses_tool_stream_and_followup(self):
        self.responses = [CALL, ANSWER]
        tool = {"type": "function", **BODY["tools"][0]["function"]}
        response = await self.responses_post({"input": "lookup", "stream": True, "tools": [tool]})
        events = [json.loads(line[6:]) for line in (await response.text()).splitlines()
                  if line.startswith("data: ")]
        self.assertEqual(events[0]["type"], "response.created")
        self.assertEqual(events[-1]["type"], "response.completed")
        self.assertTrue(any(event["type"] == "response.function_call_arguments.delta" for event in events))
        call = events[-1]["response"]["output"][0]
        self.assertEqual(call["type"], "function_call")
        self.assertEqual(json.loads(call["arguments"]), {"q": "fixture"})
        continuation = {"type": "function_call_output", "call_id": call["call_id"], "output": "result"}
        next_response = await self.responses_post({
            "input": [{"role": "user", "content": [{"type": "input_text", "text": "lookup"}]},
                      call, continuation], "tools": [tool]})
        self.assertEqual(next_response.status, 200)
        self.assertEqual(self.sent[0][:2], self.sent[-1][:2])
        self.assertEqual(self.sent[-1][2]["request"]["messages"], [
            {"role": "tool", "content": "result", "tool_call_id": call["call_id"]}])

    async def test_responses_rejects_unsupported_input_before_sending(self):
        for payload in ({"input": "hello", "previous_response_id": "resp_missing"},
                        {"input": "hello", "tools": [{"type": "web_search"}]},
                        {"input": [{"role": "user", "content": [{"type": "input_image"}]}]}):
            response = await self.responses_post(payload)
            self.assertEqual(response.status, 400)
        self.assertEqual(self.sent, [])

    async def test_bridge_nonstream(self):
        self.responses=[ANSWER]
        r=await self.bridge_post({**BODY,"stream":False})
        self.assertEqual(r.status,200);d=await r.json()
        self.assertEqual(d["choices"][0]["message"]["content"],"fixture answer")
        self.assertNotIn("usage",d)
        self.assertIn("max_completion_tokens",r.headers["X-Kestrel-Ignored-Parameters"])
        self.assertEqual(self.sent[0][2]["request"]["messages"],BODY["messages"])
    async def test_prompt_budget_rejects_before_browser_send(self):
        self.responses=[]
        for stream in (False,True):
            with patch.dict(os.environ,{"KESTREL_PROMPT_MAX_BYTES":"100"}):
                r=await self.bridge_post({**BODY,"stream":stream})
                self.assertEqual(r.status,413)
                d=(await r.json())["error"]
                self.assertEqual(d["code"],"prompt_too_large")
                self.assertEqual(d["stage"],"pre_send")
                self.assertFalse(d["message_submitted"])
                self.assertFalse(d["retryable"])
                self.assertEqual(d["budget_bytes"],100)
                self.assertGreater(d["prompt_bytes"],100)
        self.assertEqual(len(self.sent),0)

    async def test_bridge_replayed_output_is_accepted(self):
        self.responses=[ANSWER,ANSWER]
        first=await self.bridge_post({**BODY,"stream":False})
        result=await first.json()
        msg=result["choices"][0]["message"]
        self.assertIsNone(msg["refusal"])
        self.assertEqual(msg["annotations"],[])
        self.assertIsNone(result["choices"][0]["logprobs"])
        history=BODY["messages"]+[dict(msg,reasoning_content="private-extension"),{"role":"user","content":"continue"}]
        second=await self.bridge_post({**BODY,"messages":history,"stream":False})
        self.assertEqual(second.status,200)
        self.assertIn("messages[4].annotations",second.headers["X-Kestrel-Ignored-Message-Fields"])
        self.assertIn("messages[4].reasoning_content",self.api._kestrel.samples[-1]["bridge_ignored_message_fields"])
        self.assertEqual(self.sent[0][:2], self.sent[-1][:2])
        self.assertEqual(self.sent[-1][2]["request"]["messages"], [history[-1]])
        self.assertEqual((await second.json())["conversation_id"], result["conversation_id"])

    async def test_plain_text_continues_and_protects_tab_for_five_minutes(self):
        greeting = "سلام، خوبم!"
        self.responses = [greeting, "بله"]
        body = {"model": BODY["model"], "messages": [{"role": "user", "content": "سلام"}]}
        first = await self.bridge_post(body)
        result = await first.json()
        self.assertEqual(result["choices"][0]["message"]["content"], greeting)
        cid_key = "conversation:" + result["conversation_id"]
        queue = self.api._async_queue
        slot = next(slot for slot, owner in queue.pool.owners.items() if owner == cid_key)
        with patch.object(queue.pool, "clock", return_value=queue.pool.last_used[slot] + 299):
            self.assertIn(cid_key, queue.protected_sessions())
        with patch.object(queue.pool, "clock", return_value=queue.pool.last_used[slot] + 300):
            self.assertNotIn(cid_key, queue.protected_sessions())
        followup = {"role": "user", "content": "حاضری؟"}
        messages = [*body["messages"], result["choices"][0]["message"], followup]
        second = await self.bridge_post({**body, "messages": messages, "stream": True})
        self.assertIn("data: [DONE]", await second.text())
        self.assertEqual(self.sent[0][:2], self.sent[-1][:2])
        self.assertEqual(self.sent[-1][2]["request"]["messages"], [followup])

    async def test_context_prism_reuses_only_verified_catalog_and_refreshes(self):
        self.responses=[ANSWER]*4
        messages=list(BODY["messages"])
        cid=None
        with patch.dict(os.environ,{"KESTREL_CONTEXT_PRISM":"1"}):
            for i in range(4):
                first=await self.bridge_post({**BODY,"messages":messages,"stream":False})
                self.assertEqual(first.status,200)
                result=await first.json()
                if cid is None: cid=result["conversation_id"]
                self.assertEqual(result["conversation_id"],cid)
                request=self.sent[-1][2]["request"]
                if i in (0,3):
                    self.assertEqual(request["tools"],BODY["tools"])
                else:
                    self.assertNotIn("tools",request)
                    self.assertEqual(request["tool_catalog_reference"]["names"],["lookup"])
                    self.assertEqual(request["messages"],[messages[-1]])
                messages=[*messages,result["choices"][0]["message"],{"role":"user","content":f"next {i}"}]

    async def test_history_edit_uses_full_history_in_new_conversation(self):
        self.responses = [ANSWER, ANSWER]
        first = await self.bridge_post({**BODY, "stream": False})
        result = await first.json()
        messages = [dict(message) for message in BODY["messages"]]
        messages[1]["content"] = "edited"
        messages += [result["choices"][0]["message"], {"role": "user", "content": "next"}]
        second = await self.bridge_post({**BODY, "messages": messages, "stream": False})
        self.assertEqual(second.status, 200)
        self.assertNotEqual((await second.json())["conversation_id"], result["conversation_id"])
        self.assertEqual(len(self.sent[-1][2]["request"]["messages"]), len(messages))

    async def test_navigation_lease_is_acquired_before_saved_chat_navigation(self):
        self.responses=[ANSWER,ANSWER]
        first=await self.bridge_post({**BODY,"stream":False})
        result=await first.json()
        messages=[*BODY["messages"],result["choices"][0]["message"],{"role":"user","content":"next"}]
        original=fixture.FixtureDriver.navigate_conversation
        async def navigate(driver,cid):
            self.assertIsNotNone(driver._foreground_lease)
            self.assertFalse(driver._foreground_lease.released)
            self.assertEqual(driver.lab.focused,driver.target_id)
            return await original(driver,cid)
        with patch.object(fixture.FixtureDriver,"navigate_conversation",navigate):
            r=await self.bridge_post({**BODY,"messages":messages,"stream":False})
            self.assertEqual(r.status,200)
            await r.read()
        self.assertEqual(len(self.sent),2)

    async def test_tool_result_continues_verified_history(self):
        self.responses = [CALL, ANSWER]
        first = await self.bridge_post({**BODY, "stream": False})
        result = await first.json()
        assistant = result["choices"][0]["message"]
        tool = {"role": "tool", "content": "done", "tool_call_id": assistant["tool_calls"][0]["id"]}
        second = await self.bridge_post({**BODY, "messages": [*BODY["messages"], assistant, tool]})
        self.assertIn("data: [DONE]", await second.text())
        self.assertEqual(self.sent[0][:2], self.sent[-1][:2])
        self.assertEqual(self.sent[-1][2]["request"]["messages"], [tool])
        self.assertEqual(self.sent[-1][2]["request"]["previous_tool_calls"], assistant["tool_calls"])

    async def test_bridge_refusal_stream(self):
        self.responses=[json.dumps({"content":None,"tool_calls":[],"refusal":"fixture refusal"})]
        r=await self.bridge_post({**BODY,"tool_choice":"required"})
        raw=await r.text()
        rows=[json.loads(line[6:]) for line in raw.splitlines() if line.startswith("data: {")]
        self.assertTrue(any(x["choices"][0]["delta"].get("refusal")=="fixture refusal" for x in rows))
        self.assertTrue(all(x["usage"] is None and x["choices"][0]["logprobs"] is None for x in rows))
        self.assertEqual(rows[-1]["choices"][0]["finish_reason"],"stop")
        self.assertIn("data: [DONE]",raw)
        self.assertEqual(len(self.sent),1)

    async def test_buffered_snapshot_overrides_display_fragments(self):
        self.responses=[("irrelevant display labels",ANSWER)]
        r=await self.bridge_post({**BODY,"stream":False})
        self.assertEqual(r.status,200)
        self.assertEqual((await r.json())["choices"][0]["message"]["content"],"fixture answer")
        self.assertEqual(len(self.sent),1)
        self.assertEqual(self.api._kestrel.samples[-1]["bridge_attempts"][0]["text_source"],"final_snapshot")

    async def test_content_arrives_before_upstream_done(self):
        self.live_gate=asyncio.Event()
        self.responses=[json.dumps({"content":"a"*100,"tool_calls":[]})]
        try:
            r=await self.bridge_post(BODY)
            observed=[]
            async with asyncio.timeout(2):
                while not observed:
                    line=await r.content.readline()
                    if line.startswith(b"data: {"):
                        frame=json.loads(line[6:])
                        value=frame["choices"][0]["delta"].get("content")
                        if value:observed.append(value)
            self.assertFalse(self.live_gate.is_set())
            self.assertEqual(self.api._successful_responses,0)
            self.assertLess(len(observed[0]),100)
        finally:
            self.live_gate.set()
        raw=await r.text()
        for line in raw.splitlines():
            if line.startswith("data: {"):
                value=json.loads(line[6:])["choices"][0]["delta"].get("content")
                if value:observed.append(value)
        self.assertEqual("".join(observed),"a"*100)
        self.assertIn("data: [DONE]",raw)

    async def test_tagged_content_arrives_before_upstream_done(self):
        await self.check_wrapped_stream("<answer>","</answer>")

    async def test_escape_content_arrives_before_upstream_done(self):
        await self.check_wrapped_stream("<escape>","</escape>")

    async def test_fenced_content_arrives_before_upstream_done(self):
        fence=chr(96)*3
        await self.check_wrapped_stream(fence+"json\n","\n"+fence)

    async def test_labelled_content_arrives_before_upstream_done(self):
        await self.check_wrapped_stream("\ufeffJSON: ","")

    async def check_wrapped_stream(self,prefix,suffix):
        expected="متن فارسی با استریم "*12
        raw=json.dumps({"content":expected,"tool_calls":[]},ensure_ascii=False)
        self.live_gate=asyncio.Event()
        self.responses=[prefix+raw+suffix]
        observed=[]
        try:
            r=await self.bridge_post(BODY)
            async with asyncio.timeout(2):
                while not observed:
                    line=await r.content.readline()
                    if not line:self.fail("SSE ended before content")
                    if line.startswith(b"data: {"):
                        frame=json.loads(line[6:])
                        value=frame["choices"][0]["delta"].get("content")
                        if value:observed.append(value)
            self.assertFalse(self.live_gate.is_set())
            self.assertLess(len(observed[0]),len(expected))
        finally:
            self.live_gate.set()
        remaining=await r.text()
        for line in remaining.splitlines():
            if line.startswith("data: {"):
                frame=json.loads(line[6:])
                value=frame["choices"][0]["delta"].get("content")
                if value:observed.append(value)
        self.assertEqual("".join(observed),expected)
        self.assertIn("data: [DONE]",remaining)

    async def test_wrapped_invalid_suffix_never_reports_success(self):
        self.responses=['<answer>'+json.dumps({"content":"partial text "*20,"tool_calls":[]})+'</output>']
        with patch.dict(os.environ,{"KESTREL_PREFIX_SAFE_REPAIR":"0"}):
            r=await self.bridge_post(BODY)
            raw=await r.text()
        self.assertIn("invalid_model_json",raw)
        self.assertNotIn("data: [DONE]",raw)
        self.assertEqual(len(self.sent),1)

    async def test_stream_guard_repairs_tools_without_replaying_live_content(self):
        expected="متن زنده بدون تکرار"
        reply={"content":expected,"tool_calls":[{"type":"function","function":{"name":"lookup","arguments":"{\"q\":\"fixture\",}"}}]}
        self.responses=[json.dumps(reply,ensure_ascii=False)[:-1]+",}"]
        r=await self.bridge_post(BODY)
        raw=await r.text()
        rows=[json.loads(line[6:]) for line in raw.splitlines() if line.startswith("data: {")]
        content="".join(f["choices"][0]["delta"].get("content","") for f in rows)
        self.assertEqual(content,expected)
        calls=[call for f in rows for call in f["choices"][0]["delta"].get("tool_calls",[])]
        self.assertEqual(len(calls),1)
        self.assertEqual(json.loads(calls[0]["function"]["arguments"]),{"q":"fixture"})
        self.assertEqual(rows[-1]["choices"][0]["finish_reason"],"tool_calls")
        self.assertIn("data: [DONE]",raw)
        self.assertEqual(len(self.sent),1)
        trace=self.api._kestrel.samples[-1]
        self.assertEqual(trace["stream_guard_attempts"][0]["outcome"],"repaired")
        self.assertFalse(trace.get("bridge_repair_attempted",False))

    async def test_deterministic_boundary_repair_after_live_text_without_resend(self):
        reply={"content":"visible public فارسی ","tool_calls":[{"type":"function","function":{
            "name":"lookup","arguments":{"q":"fixture"}}}]}
        raw=json.dumps(reply,ensure_ascii=False,separators=(",",":"))
        reply["content"]+="x"*(807-len(raw))
        expected=reply["content"]
        raw=json.dumps(reply,ensure_ascii=False,separators=(",",":"))
        self.assertEqual(len(raw),807)
        self.assertTrue(raw.endswith("]}"))
        self.responses=[raw[:-2]+"}}"]
        r=await self.bridge_post(BODY)
        wire=await r.text()
        rows=[json.loads(line[6:]) for line in wire.splitlines() if line.startswith("data: {")]
        self.assertEqual("".join(f["choices"][0]["delta"].get("content","") for f in rows),expected)
        calls=[c for f in rows for c in f["choices"][0]["delta"].get("tool_calls",[])]
        self.assertEqual(len(calls),1)
        self.assertEqual(json.loads(calls[0]["function"]["arguments"]),{"q":"fixture"})
        self.assertEqual(rows[-1]["choices"][0]["finish_reason"],"tool_calls")
        self.assertIn("data: [DONE]",wire)
        self.assertEqual(len(self.sent),1)
        trace=self.api._kestrel.samples[-1]
        report=trace["stream_guard_attempts"][0]
        self.assertEqual(report["json_error_offset"],805)
        self.assertEqual(report["edits"],{"mismatched_closing_delimiter":1})
        self.assertFalse(trace.get("bridge_repair_attempted",False))

    async def test_redundant_quote_brace_suffix_on_live_model_correction(self):
        reply={"content":"visible correction فارسی "*10,"tool_calls":[{"type":"function","function":{
            "name":"lookup","arguments":{"q":"fixture"}}}]}
        raw=json.dumps(reply,ensure_ascii=False,separators=(",",":"))+'"}'
        self.responses=['{"{"content":"malformed initial"}',raw]
        r=await self.bridge_post(BODY)
        wire=await r.text()
        rows=[json.loads(line[6:]) for line in wire.splitlines() if line.startswith("data: {")]
        self.assertEqual("".join(f["choices"][0]["delta"].get("content","") for f in rows),reply["content"])
        calls=[c for f in rows for c in f["choices"][0]["delta"].get("tool_calls",[])]
        self.assertEqual(len(calls),1)
        self.assertEqual(json.loads(calls[0]["function"]["arguments"]),{"q":"fixture"})
        self.assertEqual(rows[-1]["choices"][0]["finish_reason"],"tool_calls")
        self.assertIn("data: [DONE]",wire)
        self.assertEqual(len(self.sent),2)
        report=self.api._kestrel.samples[-1]["stream_guard_attempts"][-1]
        self.assertEqual(report["attempt"],"repair")
        self.assertEqual(report["edits"],{"redundant_quote_brace_suffix":2})

    async def test_deterministic_boundary_repair_on_model_correction(self):
        reply={"content":"validated correction","tool_calls":[{"type":"function","function":{
            "name":"lookup","arguments":{"q":"fixture"}}}]}
        raw=json.dumps(reply,separators=(",",":"))
        self.responses=["unwrapped answer",raw[:-2]+"}}"]
        r=await self.bridge_post(BODY)
        wire=await r.text()
        rows=[json.loads(line[6:]) for line in wire.splitlines() if line.startswith("data: {")]
        self.assertEqual("".join(f["choices"][0]["delta"].get("content","") for f in rows),reply["content"])
        self.assertEqual(sum(len(f["choices"][0]["delta"].get("tool_calls",[])) for f in rows),1)
        self.assertIn("data: [DONE]",wire)
        self.assertEqual(len(self.sent),2)
        report=self.api._kestrel.samples[-1]["stream_guard_attempts"][-1]
        self.assertEqual(report["attempt"],"repair")
        self.assertEqual(report["edits"],{"mismatched_closing_delimiter":1})

    async def test_stream_guard_recovers_extra_closers_after_live_tool_reply(self):
        expected="متن زنده و فراخوانی ابزار "*12
        reply={"content":expected,"tool_calls":[{"type":"function","function":{
            "name":"lookup","arguments":{"q":"fixture"}}}]}
        raw=json.dumps(reply,ensure_ascii=False,separators=(",",":"))
        reply["content"]+="x"*(2096-len(raw))
        expected=reply["content"]
        raw=json.dumps(reply,ensure_ascii=False,separators=(",",":"))+"}}"
        self.assertEqual(len(raw),2098)
        self.responses=[raw]
        self.live_gate=asyncio.Event()
        observed=[]
        try:
            r=await self.bridge_post(BODY)
            async with asyncio.timeout(2):
                while not observed:
                    line=await r.content.readline()
                    if not line:self.fail("SSE ended before content")
                    if line.startswith(b"data: {"):
                        frame=json.loads(line[6:])
                        delta=frame["choices"][0]["delta"]
                        self.assertNotIn("tool_calls",delta)
                        if delta.get("content"):observed.append(delta["content"])
            self.assertFalse(self.live_gate.is_set())
        finally:
            self.live_gate.set()
        remainder=await r.text()
        frames=[json.loads(line[6:]) for line in remainder.splitlines() if line.startswith("data: {")]
        observed.extend(f["choices"][0]["delta"].get("content","") for f in frames)
        self.assertEqual("".join(observed),expected)
        calls=[c for f in frames for c in f["choices"][0]["delta"].get("tool_calls",[])]
        self.assertEqual(len(calls),1)
        self.assertEqual(json.loads(calls[0]["function"]["arguments"]),{"q":"fixture"})
        self.assertEqual(frames[-1]["choices"][0]["finish_reason"],"tool_calls")
        self.assertIn("data: [DONE]",remainder)
        self.assertEqual(len(self.sent),1)
        report=self.api._kestrel.samples[-1]["stream_guard_attempts"][0]
        self.assertEqual(report["json_error_offset"],2096)
        self.assertEqual(report["edits"],{"extra_closing_delimiter":2})

    async def test_stream_guard_rejects_second_object_after_live_tool_reply(self):
        reply={"content":"visible "*30,"tool_calls":[{"type":"function","function":{
            "name":"lookup","arguments":{"q":"fixture"}}}]}
        self.responses=[json.dumps(reply)+json.dumps({"content":"other","tool_calls":[]})]
        with patch.dict(os.environ,{"KESTREL_PREFIX_SAFE_REPAIR":"0"}):
            r=await self.bridge_post(BODY)
            raw=await r.text()
        self.assertIn("invalid_model_json",raw)
        self.assertNotIn("data: [DONE]",raw)
        self.assertNotIn('"tool_calls":',raw)
        self.assertEqual(len(self.sent),1)

    async def test_delta_guard_rewrites_before_visible_content(self):
        reply={"content":"hello world","tool_calls":[{"type":"function","function":{
            "name":"lookup","arguments":{"q":"fixture"}}}]}
        final=json.dumps(reply)
        self.responses=[[StreamChunk(delta='{"'),StreamChunk(delta=final[:22],replace_snapshot=True),
                         StreamChunk(delta=final[22:]),StreamChunk(delta="",finish_reason="stop",final_text=final)]]
        r=await self.bridge_post(BODY)
        raw=await r.text()
        rows=[json.loads(line[6:]) for line in raw.splitlines() if line.startswith("data: {")]
        content="".join(f["choices"][0]["delta"].get("content","") for f in rows)
        self.assertEqual(content,"hello world")
        self.assertEqual(rows[-1]["choices"][0]["finish_reason"],"tool_calls")
        self.assertIn("data: [DONE]",raw)
        self.assertEqual(len(self.sent),1)
        self.assertEqual(self.api._kestrel.samples[-1]["bridge_attempts"][0]["raw_revisions"],1)

    async def test_delta_guard_compatible_rewrite_no_duplicate_content(self):
        final='<answer>{"content":"hello world!","tool_calls":[]}</answer>'
        self.responses=[[StreamChunk(delta='{"content":"hello'),
                         StreamChunk(delta='<answer>{"content":"hello world',replace_snapshot=True),
                         StreamChunk(delta='!","tool_calls":[]}</answer>'),
                         StreamChunk(delta="",finish_reason="stop",final_text=final)]]
        r=await self.bridge_post(BODY)
        raw=await r.text()
        rows=[json.loads(line[6:]) for line in raw.splitlines() if line.startswith("data: {")]
        pieces=[f["choices"][0]["delta"]["content"] for f in rows if f["choices"][0]["delta"].get("content")]
        self.assertEqual(pieces,["hello"," world","!"])
        self.assertIn("data: [DONE]",raw)
        self.assertEqual(len(self.sent),1)

    async def test_delta_guard_final_conflict_no_tool_call_or_done(self):
        final=json.dumps({"content":"different","tool_calls":[{"type":"function","function":{
            "name":"lookup","arguments":{"q":"fixture"}}}]})
        self.responses=[[StreamChunk(delta='{"content":"hello'),
                         StreamChunk(delta=final,replace_snapshot=True),
                         StreamChunk(delta="",finish_reason="stop",final_text=final)]]
        r=await self.bridge_post(BODY)
        raw=await r.text()
        self.assertIn("hello",raw)
        self.assertNotIn("different",raw)
        self.assertNotIn('"tool_calls":',raw)
        self.assertNotIn("data: [DONE]",raw)
        self.assertEqual(len(self.sent),1)
        self.assertEqual(self.api._kestrel.samples[-1]["bridge_failure_reason"],"live_content_changed")

    async def test_delta_guard_terminal_only_rewrite_matches_visible_prefix(self):
        final='<escape>{"content":"hello world","tool_calls":[]}</escape>'
        self.responses=[('{"content":"hello',final)]
        r=await self.bridge_post(BODY)
        raw=await r.text()
        rows=[json.loads(line[6:]) for line in raw.splitlines() if line.startswith("data: {")]
        self.assertEqual("".join(f["choices"][0]["delta"].get("content","") for f in rows),"hello world")
        self.assertIn("data: [DONE]",raw)

    async def test_post_tool_repair_streams_before_upstream_done(self):
        self.responses=[CALL]
        initial=await self.bridge_post({**BODY,"stream":False})
        result=await initial.json()
        assistant=result["choices"][0]["message"]
        tool={"role":"tool","content":"fixture result","tool_call_id":assistant["tool_calls"][0]["id"]}
        body={**BODY,"messages":[*BODY["messages"],assistant,tool]}
        expected="متن اصلاح شده و زنده "*30
        self.responses=["unwrapped answer",'<answer>'+json.dumps({"content":expected,"tool_calls":[]},ensure_ascii=False)+'</answer>']
        self.live_gate=asyncio.Event()
        self.live_gate_on_send=3
        observed=[]
        try:
            r=await self.bridge_post(body)
            async with asyncio.timeout(2):
                while not observed:
                    line=await r.content.readline()
                    if not line:self.fail("SSE ended before live repair content")
                    if line.startswith(b"data: {"):
                        frame=json.loads(line[6:])
                        self.assertNotIn("error",frame)
                        delta=frame["choices"][0]["delta"]
                        self.assertNotIn("tool_calls",delta)
                        if delta.get("content"):observed.append(delta["content"])
            self.assertFalse(self.live_gate.is_set())
            self.assertEqual(len(self.sent),3)
            self.assertLess(len(observed[0]),len(expected))
        finally:
            self.live_gate.set()
        remainder=await r.text()
        for line in remainder.splitlines():
            if line.startswith("data: {"):
                frame=json.loads(line[6:])
                observed.append(frame["choices"][0]["delta"].get("content",""))
        self.assertEqual("".join(observed),expected)
        self.assertIn("data: [DONE]",remainder)
        self.assertEqual(self.sent[1][:2],self.sent[2][:2])
        self.assertIn(bridge.POST_TOOL_CONTRACT,self.sent[1][2]["output_contract"])
        row=self.api._kestrel.samples[-1]
        self.assertTrue(row["bridge_repair_succeeded"])
        self.assertGreaterEqual(row["bridge_live_content_frames"],2)

    async def test_live_repair_invalid_after_visible_content_no_third_send(self):
        self.responses=["unwrapped answer",'{"content":"visible repair text","tool_calls":[INVALID]}']
        r=await self.bridge_post(BODY)
        raw=await r.text()
        frames=[json.loads(line[6:]) for line in raw.splitlines() if line.startswith("data: {")]
        content="".join(f["choices"][0]["delta"].get("content","") for f in frames if "choices" in f)
        self.assertEqual(content,"visible repair text")
        self.assertIn("invalid_model_json",raw)
        self.assertNotIn("[DONE]",raw)
        self.assertNotIn('"tool_calls":',raw)
        self.assertEqual(len(self.sent),2)

    async def test_live_wire_through_actual_gateway_before_completion(self):
        from aiohttp import ClientSession
        from chatgpt_web2api.api_gateway import Gateway
        gateway=Gateway(self.api._config,self.client.server.port)
        await gateway.start("127.0.0.1",0)
        self.addAsyncCleanup(gateway.close)
        url="http://127.0.0.1:%s/v1/chat/completions"%gateway.runner.addresses[0][1]
        expected="Live public response فارسی "*80
        self.responses=[json.dumps({"content":expected,"tool_calls":[]},ensure_ascii=False)]
        self.live_gate=asyncio.Event()
        frames=[];wire=[]
        try:
            async with ClientSession() as client:
                async with client.post(url,json=BODY,headers={"Authorization":"Bearer fixture-key"}) as r:
                    self.assertEqual(r.headers["Content-Type"],"text/event-stream")
                    self.assertEqual(r.headers["Cache-Control"],"no-cache, no-transform")
                    self.assertEqual(r.headers["X-Accel-Buffering"],"no")
                    async with asyncio.timeout(3):
                        while not any(f["choices"][0]["delta"].get("content") for f in frames):
                            line=await r.content.readline()
                            self.assertTrue(line)
                            wire.append(line)
                            if line.startswith(b"data: {"):frames.append(json.loads(line[6:]))
                    self.assertFalse(self.live_gate.is_set())
                    self.assertIsNone(frames[-1]["choices"][0]["finish_reason"])
                    self.live_gate.set()
                    rest=await r.read()
                    wire.append(rest)
                    frames.extend(json.loads(line[6:]) for line in rest.splitlines() if line.startswith(b"data: {"))
            self.assertEqual("".join(f["choices"][0]["delta"].get("content","") for f in frames),expected)
            self.assertEqual(sum(f["choices"][0]["delta"].get("role")=="assistant" for f in frames),1)
            self.assertEqual([f["choices"][0]["finish_reason"] for f in frames if f["choices"][0]["finish_reason"] is not None],["stop"])
            self.assertTrue(b"".join(wire).endswith(b"data: [DONE]\n\n"))
            self.assertEqual(len({(f["id"],f["created"],f["model"]) for f in frames}),1)
            self.assertTrue(all(f["object"]=="chat.completion.chunk" for f in frames))
            fixture_path=os.getenv("KESTREL_TEST_WIRE_FIXTURE")
            if fixture_path:Path(fixture_path).write_bytes(b"".join(wire))
        finally:self.live_gate.set()

    async def test_progress_reasoning_is_separate_and_repair_reported(self):
        self.responses=["unwrapped answer",ANSWER]
        with patch.dict(os.environ,{"KESTREL_STREAM_PROGRESS_MODE":"reasoning"}):
            r=await self.bridge_post(BODY)
            raw=await r.text()
        self.assertEqual(r.headers["X-Kestrel-Stream-Progress-Mode"],"reasoning")
        self.assertEqual(r.headers["X-Kestrel-Stream-Progress"],"1")
        rows=[json.loads(line[6:]) for line in raw.splitlines() if line.startswith("data: {")]
        phases=[f["kestrel_progress"]["phase"] for f in rows if "kestrel_progress" in f]
        self.assertIn("repairing",phases)
        self.assertIn("validating",phases)
        self.assertEqual(phases.count("sending"),1)
        trail="".join(f["choices"][0]["delta"].get("reasoning_content","") for f in rows)
        self.assertEqual(trail.count("Kestrel"),1)
        self.assertIn(" → Correcting JSON",trail)
        text="".join(f["choices"][0]["delta"].get("content","") for f in rows)
        self.assertEqual(text,"fixture answer")
        self.assertEqual(sum(f["choices"][0]["delta"].get("role")=="assistant" for f in rows),1)
        for f in rows:
            if "kestrel_progress" in f:
                self.assertEqual(f["kestrel_progress"]["source"],"kestrel")
                self.assertTrue(f["choices"][0]["delta"]["reasoning_content"].startswith(("Kestrel · "," → "," · ")))
                self.assertNotIn("content",f["choices"][0]["delta"])
        self.assertIn("data: [DONE]",raw)
        self.assertEqual(len(self.sent),2)

    async def test_metadata_progress_does_not_open_reasoning_part_or_buffer_live_text(self):
        expected="Live public response "*100
        self.responses=[json.dumps({"content":expected,"tool_calls":[]})]
        self.live_gate=asyncio.Event()
        chunks=[]
        progress=[]
        try:
            with patch.dict(os.environ,{"KESTREL_STREAM_PROGRESS_MODE":"metadata"}):
                r=await self.bridge_post(BODY)
                self.assertEqual(r.headers["X-Kestrel-Stream-Progress-Mode"],"metadata")
                async with asyncio.timeout(2):
                    while not chunks:
                        line=await r.content.readline()
                        if not line:self.fail("SSE ended before live content")
                        if not line.startswith(b"data: {"):continue
                        f=json.loads(line[6:])
                        d=f["choices"][0]["delta"]
                        self.assertNotIn("reasoning_content",d)
                        if "kestrel_progress" in f:
                            progress.append(f["kestrel_progress"]["phase"])
                            self.assertEqual(d,{})
                        if d.get("content"):chunks.append(d["content"])
                self.assertIn("sending",progress)
                self.assertFalse(self.live_gate.is_set())
                self.assertLess(len("".join(chunks)),len(expected))
                self.live_gate.set()
                rest=await r.text()
                self.assertNotIn("reasoning_content",rest)
                for line in rest.splitlines():
                    if line.startswith("data: {"):
                        f=json.loads(line[6:])
                        value=f["choices"][0]["delta"].get("content")
                        if value:chunks.append(value)
                self.assertIn("data: [DONE]",rest)
                self.assertEqual("".join(chunks),expected)
        finally:self.live_gate.set()

    async def test_progress_failure_preserves_terminal_error_no_replay(self):
        self.responses=["bad JSON","still bad"]
        r=await self.bridge_post(BODY)
        raw=await r.text()
        rows=[json.loads(line[6:]) for line in raw.splitlines() if line.startswith("data: {")]
        self.assertEqual(rows[-2]["kestrel_progress"]["phase"],"failed")
        self.assertEqual(rows[-1]["error"]["code"],"invalid_model_json")
        self.assertNotIn("data: [DONE]",raw)
        self.assertEqual(len(self.sent),2)

    async def test_progress_optional_disabled_and_nonstream(self):
        self.responses=[ANSWER,ANSWER]
        with patch.dict(os.environ,{"KESTREL_STREAM_PROGRESS":"0"}):
            r=await self.bridge_post(BODY)
            self.assertNotIn("X-Kestrel-Stream-Progress",r.headers)
            self.assertNotIn("reasoning_content",await r.text())
        r=await self.bridge_post({**BODY,"stream":False})
        self.assertNotIn("X-Kestrel-Stream-Progress",r.headers)
        self.assertNotIn("reasoning_content",(await r.json())["choices"][0]["message"])

    async def test_live_repair_tools_remain_validated(self):
        self.responses=["unwrapped answer",json.dumps({"content":"visible repair","tool_calls":[{"type":"function","function":{
            "name":"lookup","arguments":{"q":"fixture"}}}]})]
        r=await self.bridge_post(BODY)
        raw=await r.text()
        rows=[json.loads(line[6:]) for line in raw.splitlines() if line.startswith("data: {")]
        self.assertEqual("".join(x["choices"][0]["delta"].get("content","") for x in rows),"visible repair")
        self.assertEqual(rows[-1]["choices"][0]["finish_reason"],"tool_calls")
        self.assertEqual(sum(len(x["choices"][0]["delta"].get("tool_calls",[])) for x in rows),1)
        self.assertIn("data: [DONE]",raw)
        self.assertEqual(len(self.sent),2)

    async def test_live_repair_disabled_keeps_buffered_delivery(self):
        self.responses=["bad JSON",ANSWER]
        with patch.dict(os.environ,{"KESTREL_LIVE_REPAIR":"0"}):
            r=await self.bridge_post(BODY)
            raw=await r.text()
        self.assertIn("fixture answer",raw)
        self.assertIn("data: [DONE]",raw)
        self.assertFalse(self.api._kestrel.samples[-1].get("bridge_live_content_frames",0))

    async def test_batch_tool_calling_stream_delivers_ordered_calls_and_all_results_in_one_turn(self):
        raw=json.dumps({"content":None,"tool_calls":[{"type":"function","function":{
            "name":"lookup","arguments":{"q":q}}} for q in ("first","second","third")]})
        self.responses=[raw,ANSWER]
        body={**BODY,"messages":[{"role":"user","content":"Read three independent items."}],"stream":True}
        r=await self.bridge_post(body)
        self.assertEqual(r.status,200)
        wire=await r.text()
        rows=[json.loads(line[6:]) for line in wire.splitlines() if line.startswith("data: {")]
        calls=[c for f in rows for c in f["choices"][0]["delta"].get("tool_calls",[])]
        self.assertEqual([c["index"] for c in calls],[0,1,2])
        self.assertEqual([json.loads(c["function"]["arguments"])["q"] for c in calls],["first","second","third"])
        self.assertEqual(len({c["id"] for c in calls}),3)
        self.assertEqual(rows[-1]["choices"][0]["finish_reason"],"tool_calls")
        self.assertIn("data: [DONE]",wire)
        assistant={"role":"assistant","content":None,"tool_calls":[
            {k:v for k,v in c.items() if k!="index"} for c in calls]}
        # A caller may return independent results out of execution order.
        results=[{"role":"tool","tool_call_id":calls[i]["id"],"content":"fixture result "+str(i)}
                 for i in (2,0,1)]
        body["messages"] += [assistant,*results]
        r=await self.bridge_post({**body,"stream":False})
        self.assertEqual(r.status,200)
        self.assertEqual((await r.json())["choices"][0]["finish_reason"],"stop")
        self.assertEqual(len(self.sent),2)
        self.assertEqual(self.sent[0][:2],self.sent[1][:2])
        request=self.sent[-1][2]["request"]
        self.assertEqual(request["messages"],results)
        self.assertEqual(request["tool_result_bindings"],[
            {"tool_call_id":x["tool_call_id"],"function_name":"lookup"} for x in results])
        self.assertIn(bridge.BATCH_TOOL_RESULT_CONTRACT,self.sent[-1][2]["instruction"])

    async def test_tool_action_guard_preserves_tool_loop_and_stop(self):
        self.responses=[CALL,CALL,ANSWER]
        body={**BODY,"messages":[{"role":"user","content":"Verify actual server memory and container memory."}],"stream":False}
        r=await self.bridge_post(body)
        self.assertEqual(r.status,200)
        first=(await r.json())["choices"][0]["message"]
        self.assertEqual(len(first["tool_calls"]),1)
        result={"role":"tool","tool_call_id":first["tool_calls"][0]["id"],"content":"Partial evidence: only container memory."}
        body["messages"] += [first,result]
        r=await self.bridge_post(body)
        self.assertEqual(r.status,200)
        second=(await r.json())["choices"][0]["message"]
        self.assertEqual(len(second["tool_calls"]),1)
        wire=self.sent[-1][2]
        self.assertIn(bridge.TOOL_ACTION_POST_RESULT,wire["instruction"])
        self.assertIn("selection_hints",wire["request"]["tool_catalog_reference"])
        self.assertEqual(wire["request"]["tool_choice"],"auto")
        body["messages"] += [second,{"role":"tool","tool_call_id":second["tool_calls"][0]["id"],"content":"Full evidence."}]
        r=await self.bridge_post(body)
        self.assertEqual(r.status,200)
        choice=(await r.json())["choices"][0]
        self.assertEqual(choice["finish_reason"],"stop")
        self.assertEqual(len(self.sent),3)

    async def test_unverified_catalog_forces_full_refresh_without_history_replay(self):
        from chatgpt_web2api.kestrel import active_trace
        self.responses=[ANSWER,ANSWER,ANSWER]
        original=fixture.FixtureDriver.send_and_stream
        count=0
        async def send(driver,text,*args,**kwargs):
            nonlocal count
            count+=1
            if count==1:
                trace=active_trace.get()
                trace["bridge_catalog_input_unverified"]=True
            async for chunk in original(driver,text,*args,**kwargs):
                yield chunk
        messages=[{"role":"user","content":"first"}]
        with patch.object(fixture.FixtureDriver,"send_and_stream",send):
            for i in range(3):
                r=await self.bridge_post({**BODY,"messages":messages,"stream":False})
                self.assertEqual(r.status,200)
                result=await r.json()
                request=self.sent[-1][2]["request"]
                if i<2:self.assertEqual(request["tools"],BODY["tools"])
                else:self.assertIn("tool_catalog_reference",request)
                if i>0:self.assertEqual(request["messages"],[messages[-1]])
                messages += [result["choices"][0]["message"],{"role":"user","content":f"next {i}"}]

    async def test_context_prism_defers_refresh_for_complete_tool_result(self):
        self.responses=[ANSWER,ANSWER,CALL,ANSWER,ANSWER]
        messages=[{"role":"user","content":"first"}]
        for i in range(3):
            r=await self.bridge_post({**BODY,"messages":messages,"stream":False})
            result=await r.json()
            self.assertEqual(r.status,200)
            assistant=result["choices"][0]["message"]
            if i<2:messages += [assistant,{"role":"user","content":f"next {i}"}]
        tool={"role":"tool","content":"fixture","tool_call_id":assistant["tool_calls"][0]["id"]}
        messages += [assistant,tool]
        r=await self.bridge_post({**BODY,"messages":messages,"stream":False})
        result=await r.json()
        self.assertEqual(r.status,200)
        request=self.sent[-1][2]["request"]
        self.assertEqual(request["messages"],[tool])
        self.assertNotIn("tools",request)
        self.assertEqual(request["tool_catalog_reference"]["names"],["lookup"])
        self.assertIn(bridge.POST_TOOL_CONTRACT,self.sent[-1][2]["output_contract"])
        messages += [result["choices"][0]["message"],{"role":"user","content":"after tool"}]
        r=await self.bridge_post({**BODY,"messages":messages,"stream":False})
        self.assertEqual(r.status,200)
        await r.read()
        self.assertEqual(self.sent[-1][2]["request"]["tools"],BODY["tools"])

    async def test_prefix_repair_disabled_preserves_previous_fail_closed_behavior(self):
        self.responses=['{"content":"partial visible text","tool_calls":[INVALID]}']
        with patch.dict(os.environ,{"KESTREL_PREFIX_SAFE_REPAIR":"0"}):
            r=await self.bridge_post(BODY)
            raw=await r.text()
        frames=[json.loads(line[6:]) for line in raw.splitlines() if line.startswith("data: {")]
        content="".join(f["choices"][0]["delta"].get("content","") for f in frames if "choices" in f)
        self.assertEqual(content,"partial visible text")
        self.assertIn("invalid_model_json",raw)
        self.assertNotIn("[DONE]",raw)
        self.assertEqual(len(self.sent),1)

    async def test_repair_reply_preserving_emitted_prefix_validates_tool_and_suffix(self):
        prefix='متن عمومی "fixture"\n'
        suffix=" ادامه"
        tool={"type":"function","function":{"name":"lookup","arguments":{"q":"fixture"}}}
        invalid=json.dumps({"content":prefix,"tool_calls":[tool]},ensure_ascii=False)[:-2]+"}"
        # Corrupt outer array closure, not any argument values.
        self.responses=[invalid,json.dumps({"content":prefix+suffix,"tool_calls":[tool]},ensure_ascii=False)]
        self.live_gate=asyncio.Event()
        self.live_gate_on_send=2
        observed=[]
        try:
            r=await self.bridge_post(BODY)
            async with asyncio.timeout(3):
                while "".join(observed)!=prefix:
                    line=await r.content.readline()
                    self.assertTrue(line)
                    if not line.startswith(b"data: {"):continue
                    f=json.loads(line[6:])
                    d=f["choices"][0]["delta"]
                    self.assertNotIn("tool_calls",d)
                    if d.get("content"):observed.append(d["content"])
                while len(self.sent)<2:await asyncio.sleep(.005)
            self.assertEqual(self.sent[0][:2],self.sent[1][:2])
            self.assertEqual(self.sent[1][2]["emitted_content_prefix"],prefix)
            self.assertEqual(self.sent[1][2]["bridge_event"],"response_rejected_preserve_emitted_prefix")
            self.live_gate.set()
            raw=await r.text()
        finally:self.live_gate.set()
        rows=[json.loads(line[6:]) for line in raw.splitlines() if line.startswith("data: {")]
        content="".join(observed)+"".join(f["choices"][0]["delta"].get("content","") for f in rows)
        self.assertEqual(content,prefix+suffix)
        calls=[c for f in rows for c in f["choices"][0]["delta"].get("tool_calls",[])]
        self.assertEqual(len(calls),1)
        self.assertEqual(json.loads(calls[0]["function"]["arguments"]),{"q":"fixture"})
        self.assertIn("data: [DONE]",raw)
        self.assertEqual(len(self.sent),2)

    async def assert_prefix_repair_rejected(self,repair):
        prefix="already visible"
        first='{"content":"already visible","tool_calls":[INVALID]}'
        self.responses=[first,repair]
        r=await self.bridge_post(BODY)
        raw=await r.text()
        rows=[json.loads(line[6:]) for line in raw.splitlines() if line.startswith("data: {")]
        self.assertEqual("".join(f["choices"][0]["delta"].get("content","") for f in rows if "choices" in f),prefix)
        self.assertTrue(any("error" in f for f in rows))
        self.assertFalse(any(f["choices"][0]["delta"].get("tool_calls") for f in rows if "choices" in f))
        self.assertNotIn("data: [DONE]",raw)
        self.assertEqual(len(self.sent),2)

    async def test_prefix_repair_rejects_changed_prefix(self):
        await self.assert_prefix_repair_rejected(json.dumps({"content":"rewritten","tool_calls":[]}))

    async def test_prefix_repair_rejects_undeclared_tool(self):
        await self.assert_prefix_repair_rejected(json.dumps({"content":"already visible suffix","tool_calls":[
            {"type":"function","function":{"name":"not_declared","arguments":{}}}]}))

    async def test_prefix_repair_rejects_second_failure(self):
        await self.assert_prefix_repair_rejected('{"content":"already visible","tool_calls":[INVALID]}')

    async def test_terminal_sse_written_after_owned_lease_released(self):
        from aiohttp import web
        self.responses=[ANSWER]
        original=web.StreamResponse.write
        observed=[]
        async def write(response,data):
            if b"data: [DONE]" in data:
                pool=self.api._async_queue.pool
                observed.append((len(pool.leased),len(self.sent)))
            return await original(response,data)
        with patch.object(web.StreamResponse,"write",write):
            r=await self.bridge_post(BODY)
            self.assertTrue(r.headers.get("X-Request-ID"))
            raw=await r.text()
        self.assertEqual(observed,[(0,1)])
        self.assertIn("data: [DONE]",raw)
        self.assertEqual(self.api._kestrel.samples[-1]["status"],"200")
        self.assertEqual(self.api._kestrel.samples[-1]["bridge_delivery_state"],"written")
        self.assertTrue(self.api._kestrel.samples[-1]["bridge_sse_done_written"])
        self.assertEqual(self.api._successful_responses,1)

    async def test_client_closes_after_done_without_duplicate_failure(self):
        # Real local HTTP socket, production-style handler cancellation.
        self.client.server.runner.server.handler_cancellation=True
        self.responses=[ANSWER,ANSWER]
        r=await self.bridge_post(BODY)
        async with asyncio.timeout(2):
            while True:
                line=await r.content.readline()
                if line==b"data: [DONE]\n":break
                if not line:self.fail("missing terminal frame")
        r.close()
        async with asyncio.timeout(2):
            while not self.api._kestrel.samples:await asyncio.sleep(.005)
        self.assertEqual(self.api._kestrel.samples[-1]["status"],"200")
        self.assertEqual(self.api._kestrel.samples[-1]["bridge_delivery_state"],"written")
        self.assertEqual(self.api._failed_requests,{})
        second=await self.bridge_post(BODY)
        self.assertEqual(second.status,200)
        self.assertIn("[DONE]",await second.text())

    async def test_duplicate_calls_filtered_before_sse_and_history(self):
        call=json.loads(CALL)["tool_calls"][0]
        duplicate={**call,"id":"another"}
        distinct={**call,"id":"distinct","function":{**call["function"],"arguments":{"q":"different"}}}
        raw=json.dumps({"content":None,"tool_calls":[call,duplicate,distinct]})
        self.responses=[raw,ANSWER]
        body={**BODY,"messages":[{"role":"user","content":"first task"}]}
        r=await self.bridge_post(body)
        wire=await r.text()
        rows=[json.loads(line[6:]) for line in wire.splitlines() if line.startswith("data: {")]
        calls=[c for f in rows for c in f["choices"][0]["delta"].get("tool_calls",[])]
        self.assertEqual(len(calls),2)
        self.assertEqual([c["index"] for c in calls],[0,1])
        self.assertEqual([json.loads(c["function"]["arguments"])["q"] for c in calls],["fixture","different"])
        self.assertIn("duplicate_tools",[f["kestrel_progress"]["phase"] for f in rows if "kestrel_progress" in f])
        self.assertIn("data: [DONE]",wire)
        reply={"role":"assistant","content":None,"tool_calls":[{k:v for k,v in c.items() if k!="index"} for c in calls]}
        results=[{"role":"tool","tool_call_id":c["id"],"content":"result"} for c in calls]
        r=await self.bridge_post({**body,"messages":[*body["messages"],reply,*results],"stream":False})
        self.assertEqual(r.status,200)
        self.assertEqual((await r.json())["choices"][0]["message"]["content"],"fixture answer")
        self.assertEqual(self.sent[-1][2]["request"]["messages"],results)
        self.assertEqual(len(self.sent),2)

    async def test_duplicate_guard_nonstream_and_opt_out(self):
        call=json.loads(CALL)["tool_calls"][0]
        raw=json.dumps({"content":None,"tool_calls":[call,{**call,"id":"same-again"}]})
        self.responses=[raw,raw]
        r=await self.bridge_post({**BODY,"stream":False})
        self.assertEqual(r.status,200)
        self.assertEqual(len((await r.json())["choices"][0]["message"]["tool_calls"]),1)
        with patch.dict(os.environ,{"KESTREL_DUPLICATE_TOOL_GUARD":"0"}):
            r=await self.bridge_post({**BODY,"stream":False,"messages":[{"role":"user","content":"repeat explicitly"}]})
            self.assertEqual(r.status,200)
            self.assertEqual(len((await r.json())["choices"][0]["message"]["tool_calls"]),2)

    async def test_bridge_stream_tool_calls(self):
        self.responses=[CALL]
        r=await self.bridge_post(BODY)
        self.assertEqual(r.status,200)
        raw=await r.text()
        rows=[json.loads(line[6:]) for line in raw.splitlines() if line.startswith("data: {")]
        self.assertEqual(rows[-1]["choices"][0]["finish_reason"],"tool_calls")
        calls=[x["choices"][0]["delta"]["tool_calls"] for x in rows if "tool_calls" in x["choices"][0]["delta"]]
        self.assertEqual(calls[0][0]["function"]["name"],"lookup")
        self.assertIn("data: [DONE]",raw);self.assertNotIn("model-id",raw)
    async def test_bridge_internal_catalog_control_same_chat_only(self):
        self.responses=[ANSWER,'{"bridge_control":"list_tools"}',CALL]
        body={**BODY,"messages":[{"role":"user","content":"first task"}],"stream":False}
        r=await self.bridge_post(body)
        self.assertEqual(r.status,200)
        result=await r.json()
        followup={"role":"user","content":"use the caller tool for the new task"}
        body["messages"] += [result["choices"][0]["message"],followup]
        r=await self.bridge_post({**body,"stream":True})
        raw=await r.text()
        self.assertIn("data: [DONE]",raw)
        self.assertNotIn("bridge_control",raw)
        self.assertIn('"finish_reason": "tool_calls"',raw)
        self.assertEqual(len(self.sent),3)
        self.assertEqual(self.sent[0][:2],self.sent[-1][:2])
        self.assertEqual(self.sent[1][2]["request"]["messages"],[followup])
        follow=self.sent[2][2]
        self.assertEqual(follow["bridge_event"],"tool_catalog")
        self.assertEqual(follow["request"]["tools"],body["tools"])
        self.assertEqual(follow["task_anchor"]["original_user_task"],followup["content"])
        self.assertNotIn("messages",follow["request"])

    async def test_bridge_catalog_control_does_not_loop(self):
        self.responses=[ANSWER,'{"bridge_control":"list_tools"}','{"bridge_control":"list_tools"}']
        body={**BODY,"messages":[{"role":"user","content":"first task"}],"stream":False}
        r=await self.bridge_post(body);result=await r.json()
        body["messages"] += [result["choices"][0]["message"],{"role":"user","content":"next"}]
        r=await self.bridge_post(body)
        self.assertEqual(r.status,502)
        self.assertEqual(len(self.sent),3)

    async def test_bridge_single_repair_same_chat(self):
        self.responses=["bad JSON",ANSWER]
        r=await self.bridge_post({**BODY,"stream":False})
        self.assertEqual(r.status,200)
        self.assertEqual(len(self.sent),2)
        self.assertEqual(self.sent[0][:2],self.sent[1][:2])
        self.assertEqual(self.sent[1][2],bridge.repair_prompt(BODY))
        row=self.api._kestrel.samples[-1]
        self.assertEqual([x["kind"] for x in row["bridge_attempts"]],["initial","repair"])
        self.assertEqual([x["outcome"] for x in row["bridge_attempts"]],["complete","complete"])
        self.assertEqual(row["bridge_initial_failure_reason"],"invalid_json")
        self.assertEqual(row["bridge_finish_reason"],"stop")
        self.assertTrue(row["bridge_repair_succeeded"])
    async def test_bridge_failed_repair_stops(self):
        self.responses=["bad JSON","still bad"]
        r=await self.bridge_post({**BODY,"stream":False})
        self.assertEqual(r.status,502);self.assertEqual(len(self.sent),2)
        error=(await r.json())["error"]
        self.assertEqual(error["code"],"invalid_model_json")
        self.assertTrue(error["response_completed"])
        self.assertIn("conversation_id",error)
        self.responses=[ANSWER]
        followup={"role":"user","content":"new question after failed reply"}
        r=await self.bridge_post({**BODY,"messages":[*BODY["messages"],followup],"stream":False})
        self.assertEqual(r.status,200)
        result=await r.json()
        self.assertEqual(result["conversation_id"],error["conversation_id"])
        self.assertEqual(self.sent[-1][2]["request"]["messages"],[followup])
        self.assertEqual(self.sent[-1][2]["request"]["tools"],BODY["tools"])
    async def test_bridge_fence_does_not_send_repair(self):
        fence=chr(96)*3
        self.responses=[fence+"json\n"+ANSWER+"\n"+fence]
        r=await self.bridge_post({**BODY,"stream":False})
        self.assertEqual(r.status,200)
        self.assertEqual(len(self.sent),1)
        self.assertEqual(self.api._kestrel.samples[-1]["bridge_initial_reply_shape"],"json_fence")

    async def test_bridge_duplicate_reports_original_failure(self):
        self.responses=["plain answer","plain repair"]
        body={**BODY,"stream":False}
        r=await self.bridge_post(body);self.assertEqual(r.status,502)
        request_id=r.headers["X-Request-ID"]
        r=await self.bridge_post(body);self.assertEqual(r.status,422)
        error=(await r.json())["error"]
        self.assertEqual(error["code"],"duplicate_failed_request")
        self.assertEqual(error["original_error_code"],"invalid_model_json")
        self.assertEqual(error["original_request_id"],request_id)
        self.assertGreater(error["remaining_seconds"],0)
        self.assertEqual(len(self.sent),2)

    async def test_bridge_uncertain_send_never_replayed(self):
        self.responses=[SendReadinessError("uncertain")]
        r=await self.bridge_post({**BODY,"stream":False})
        self.assertGreaterEqual(r.status,400);self.assertEqual(len(self.sent),1)
    async def test_bridge_stream_error_no_done(self):
        self.responses=["bad JSON","still bad"]
        r=await self.bridge_post(BODY);raw=await r.text()
        self.assertIn("invalid_model_json",raw);self.assertNotIn("[DONE]",raw)
        async with asyncio.timeout(2):
            while not self.api._kestrel.samples:await asyncio.sleep(.005)
        row=self.api._kestrel.samples[-1]
        self.assertEqual(row["status"],"stream_error")
        self.assertEqual(row["http_status"],200)
        self.assertEqual(row["bridge_failure_reason"],"invalid_json")
    async def test_bridge_route_mismatch_refuses_repair(self):
        self.responses=["bad JSON",ANSWER]
        with patch.object(fixture.FixtureDriver,"_is_url_at_conversation",return_value=False):
            r=await self.bridge_post({**BODY,"stream":False})
        self.assertEqual(r.status,502);self.assertEqual(len(self.sent),1)
# Do not run parent fixture test methods under changed protocol mode.
for name in dir(fixture.OwnedPoolTests):
    if name.startswith("test_"):setattr(BridgeHTTPTests,name,None)
