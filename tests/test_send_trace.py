import json
import unittest
from unittest.mock import patch
from chatgpt_web2api.send_trace import SendTrace

class SendTraceTests(unittest.TestCase):
    def test_timing_and_redaction(self):
        t=SendTrace("fixture",1)
        t.stamps={"helper_dispatch":1,"post_seen":2,"parse_start":2.01,
                  "hash_start":2.02,"hash_end":2.03,"parse_end":2.04,
                  "http_headers":4,"identity_resolved":4.01}
        t.mismatch("private value","private  value",8)
        t.update(post_browser_wall_ms=2000,post_cdp_timestamp=2,headers_cdp_timestamp=4,
                 cdp_sendStart=1,cdp_sendEnd=4,cdp_receiveHeadersStart=50)
        t.helper({"sendTrace":{"send_click_wall_ms":1900,"input_events":2,
                               "unapproved":"private secret"}})
        with self.assertLogs("chatgpt_web2api.send_trace",level="INFO") as logs:
            t.close()
        text=logs.output[0]
        self.assertNotIn("private",text)
        report=json.loads(text.split(" phase=final ",1)[1])
        self.assertEqual(report["browser_click_to_post_ms"],100)
        self.assertEqual(report["dispatch_to_identity_ms"],3010)
        self.assertEqual(report["browser_post_to_headers_ms"],2000)
        self.assertEqual(report["cdp_upload_ms"],3)
        self.assertTrue(report["whitespace_only_change"])

    def test_canonical_json_diagnostic_only(self):
        t=SendTrace("fixture",1)
        t.mismatch('{"secret":"value","x":1}','{"x":1,"secret":"value"}',2)
        self.assertTrue(t.fields["canonical_json_match"])
        t.mismatch('{"x":1}','{"x":2}',5)
        self.assertFalse(t.fields["canonical_json_match"])
        self.assertNotIn("secret",json.dumps(t.fields))

    def test_browser_stage_allowlist_and_click_metadata(self):
        t=SendTrace("fixture",1)
        t.helper({"sendTrace":{"click_events":2,"click_editor_matches":False,
            "stage_changes":[{"stage":"inserting","ms":10},{"stage":"private text","ms":20},
                             {"stage":"sending","ms":30},{"stage":"verifying","ms":"bad"}]}})
        self.assertEqual(t.fields["stage_changes"],[{"stage":"inserting","ms":10},{"stage":"sending","ms":30}])
        self.assertEqual(t.fields["click_events"],2)
        self.assertFalse(t.fields["click_editor_matches"])
        self.assertNotIn("private",json.dumps(t.fields))

    def test_disabled(self):
        with patch.dict("os.environ",{"KESTREL_SEND_TRACE":"0"}):
            t=SendTrace("fixture",1)
            t.mark("post_seen")
            t.update(test=1)
            self.assertEqual(t.stamps,{})
            self.assertEqual(t.fields,{})
