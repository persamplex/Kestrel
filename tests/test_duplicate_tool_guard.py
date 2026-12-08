import json
import unittest
from unittest.mock import patch
from chatgpt_web2api.duplicate_tool_guard import filter_calls
from chatgpt_web2api.json_bridge import parse_reply,BridgeError

def call(i,name,args):
    return {"id":i,"type":"function","function":{"name":name,"arguments":args}}

class DuplicateToolGuardTests(unittest.TestCase):
    def test_exact_canonical_argument_equality_with_order_preserved(self):
        calls=[call("a","render",'{"a":1,"b":{"z":2,"y":[3,4]}}'),
               call("b","render",'{"b":{"y":[3,4],"z":2},"a":1}'),
               call("c","render",'{"a":1,"b":{"z":2,"y":[4,3]}}'),
               call("d","other",'{"a":1,"b":{"z":2,"y":[3,4]}}'),
               call("e","render",'{"a":"1","b":{"z":2,"y":[3,4]}}')]
        message={"role":"assistant","content":None,"tool_calls":calls}
        filtered,removed=filter_calls(message)
        self.assertEqual(removed,1)
        self.assertEqual([x["id"] for x in filtered["tool_calls"]],["a","c","d","e"])
        self.assertEqual(len(message["tool_calls"]),5)
        self.assertEqual(filter_calls(message)[1],1)
        self.assertEqual(filter_calls({"tool_calls":[calls[0]]})[1],0)
        with patch.dict("os.environ",{"KESTREL_DUPLICATE_TOOL_GUARD":"0"}):
            self.assertEqual(filter_calls(message),(message,0))

    def test_original_invalid_parallel_or_schema_is_not_normalized(self):
        body={"tools":[{"type":"function","function":{"name":"render","strict":True,
              "parameters":{"type":"object","properties":{"a":{"type":"integer"}},
              "required":["a"],"additionalProperties":False}}}],
              "parallel_tool_calls":False}
        raw=json.dumps({"content":None,"tool_calls":[call("a","render",'{"a":1}'),call("b","render",'{"a":1}')]})
        with self.assertRaises(BridgeError):parse_reply(raw,body)
        raw=json.dumps({"content":None,"tool_calls":[call("a","render",'{"a":1}'),call("b","render",'{"a":"1"}')]})
        with self.assertRaises(BridgeError):parse_reply(raw,{**body,"parallel_tool_calls":True})
