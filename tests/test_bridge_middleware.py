import json
import unittest
from unittest.mock import patch
from chatgpt_web2api.bridge_middleware import BridgeTurnManager,task_anchor,CONTROL_HINT,TASK_HINT
from chatgpt_web2api.json_bridge import BridgeError,prompt,repair_prompt,strict_loads

BODY={"model":"GPT-6.2-high","messages":[{"role":"system","content":"rules"},
      {"role":"user","content":"original task"}],
      "tools":[{"type":"function","function":{"name":"lookup","parameters":{"type":"object"}}}]}

class BridgeMiddlewareTests(unittest.TestCase):
    def test_control_is_exact_scoped_and_single_use(self):
        m=BridgeTurnManager(BODY,{"sha256":"fixture","names":["lookup"]})
        for raw in ('{"bridge_control":"list_tools","content":"extra"}',
                    'text {"bridge_control":"list_tools"}','{"bridge_control":"execute"}',
                    '{"bridge_control":"list_tools","bridge_control":"list_tools"}'):
            self.assertFalse(m.wants_catalog(raw))
        self.assertTrue(m.wants_catalog('{"bridge_control":"list_tools"}'))
        payload=m.catalog()
        self.assertEqual(payload["request"]["tools"],BODY["tools"])
        self.assertFalse(m.wants_catalog('{"bridge_control":"list_tools"}'))
        with self.assertRaises(BridgeError):m.repair()
        self.assertFalse(BridgeTurnManager(BODY).wants_catalog('{"bridge_control":"list_tools"}'))
        self.assertFalse(BridgeTurnManager({**BODY,"tool_choice":"none"},{"sha256":"fixture"}).wants_catalog('{"bridge_control":"list_tools"}'))

    def test_repair_anchors_original_task_without_large_history(self):
        body={**BODY,"messages":[*BODY["messages"],{"role":"assistant","content":None,
              "tool_calls":[{"id":"call_a","type":"function","function":{"name":"lookup","arguments":"{}"}}]},
              {"role":"tool","tool_call_id":"call_a","content":"result"*10000}]}
        p=repair_prompt(body,reason="invalid_json")
        self.assertEqual(p["bridge_event"],"response_rejected")
        self.assertEqual(p["task_anchor"]["original_user_task"],"original task")
        self.assertEqual(p["task_anchor"]["latest_input_role"],"tool")
        self.assertEqual(p["task_anchor"]["latest_tool_result_bindings"],[{"tool_call_id":"call_a","function_name":"lookup"}])
        self.assertLess(len(json.dumps(p)),5000)
        self.assertNotIn("result"*10,json.dumps(p))
        self.assertEqual(repair_prompt(body,reason="unknown_function")["tool_constraints"]["definitions"],body["tools"])
        large={**BODY,"messages":[{"role":"user","content":"x"*10000}]}
        self.assertNotIn("original_user_task",task_anchor(large))
        self.assertIn("original_user_task_reference",task_anchor(large))

    def test_prompt_task_and_control_only_on_catalog_reference(self):
        p=strict_loads(prompt(BODY,BODY["model"]))
        self.assertIn(TASK_HINT,p["instruction"])
        self.assertNotIn(CONTROL_HINT,p["instruction"])
        ref={"sha256":"fixture","names":["lookup"]}
        p=strict_loads(prompt(BODY,BODY["model"],continuation=True,tool_catalog_reference=ref))
        self.assertIn(CONTROL_HINT,p["instruction"])
        with patch.dict("os.environ",{"KESTREL_BRIDGE_CATALOG_CONTROL":"0"}):
            self.assertNotIn(CONTROL_HINT,strict_loads(prompt(BODY,BODY["model"],continuation=True,tool_catalog_reference=ref))["instruction"])

    def test_prefix_repair_literal_data_bounded_and_single_use(self):
        from chatgpt_web2api.bridge_middleware import MAX_EMITTED_REPAIR_PREFIX
        prefix='متن فارسی "quoted"\\n\n  '
        m=BridgeTurnManager(BODY)
        for reason in ("tool_choice","schema_mismatch","live_content_changed"):
            self.assertFalse(m.can_repair_preserving_emitted_prefix(reason,prefix))
        self.assertFalse(m.can_repair_preserving_emitted_prefix("invalid_json",""))
        self.assertFalse(m.can_repair_preserving_emitted_prefix("invalid_json","x"*(MAX_EMITTED_REPAIR_PREFIX+1)))
        with patch.dict("os.environ",{"KESTREL_PREFIX_SAFE_REPAIR":"0"}):
            self.assertFalse(m.can_repair_preserving_emitted_prefix("invalid_json",prefix))
        p=m.repair_reply_preserving_emitted_prefix("invalid_json",prefix)
        self.assertEqual(p["bridge_event"],"response_rejected_preserve_emitted_prefix")
        self.assertEqual(p["emitted_content_prefix"],prefix)
        self.assertEqual(p["task_anchor"]["original_user_task"],"original task")
        self.assertFalse(m.can_repair_preserving_emitted_prefix("invalid_json",prefix))
        with self.assertRaises(BridgeError):m.repair_reply_preserving_emitted_prefix("invalid_json",prefix)

    def test_batch_calling_catalog_follows_caller_parallel_permission(self):
        from chatgpt_web2api.json_bridge import BATCH_TOOL_CALLING_CONTRACT,BATCH_TOOL_CALLING_OUTPUT
        for parallel in (True,False):
            m=BridgeTurnManager({**BODY,"parallel_tool_calls":parallel})
            payload=m.catalog()
            self.assertEqual(BATCH_TOOL_CALLING_CONTRACT in payload["instruction"],parallel)
            self.assertEqual(BATCH_TOOL_CALLING_OUTPUT in payload["output_contract"],parallel)
            self.assertEqual(payload["request"]["parallel_tool_calls"],parallel)
