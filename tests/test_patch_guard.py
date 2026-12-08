import json
import unittest
from chatgpt_web2api.network_reply import NetworkReply

CID="00000000-0000-0000-0000-000000000001"
UID="00000000-0000-0000-0000-000000000002"
MID="00000000-0000-0000-0000-000000000003"

def feed(n,obj):
    n.feed(("data: "+json.dumps(obj,ensure_ascii=False)+"\n\n").encode())

def snapshot():
    return {"conversation_id":CID,"message":{"id":MID,"author":{"role":"assistant"},
        "channel":"final","recipient":"all","status":"in_progress","end_turn":False,
        "content":{"content_type":"text","parts":["سلام"]}}}

class PatchGuardTests(unittest.IsolatedAsyncioTestCase):
    def reader(self):
        n=NetworkReply(CID)
        feed(n,{"type":"input_message","input_message":{"id":UID},"conversation_id":CID})
        feed(n,snapshot())
        return n

    async def test_supported_patch_batch_and_read_only_test(self):
        n=self.reader()
        feed(n,{"o":"patch","p":"","v":[
            {"o":"test","p":"/message/content/parts/0","v":"سلام"},
            {"o":"append","p":"/message/content/parts/0","v":" دنیا"},
            {"o":"add","p":"/message/content/parts/-","v":"!"},
            {"o":"replace","p":"/message/status","v":"finished_successfully"},
            {"o":"replace","p":"/message/end_turn","v":True}]})
        n.feed(b"data: [DONE]\n\n")
        self.assertEqual(n.result(UID),(CID,"سلام دنیا\n!"))
        self.assertFalse(n.error_details)

    async def test_compact_append_inherits_operation_and_path(self):
        n=self.reader()
        feed(n,{"o":"append","p":"/message/content/parts/0","v":" "})
        feed(n,{"v":"world"})
        self.assertEqual(n._live_candidate(UID),(MID,"سلام world"))

    async def test_bad_patch_is_classified_and_never_finishes(self):
        for op,path,value,kind in (
            ("secret-op","/message/content/parts/0","private","unsupported_patch_operation"),
            ("replace","/message/content/parts/-1","private","invalid_array_index"),
            ("add","/message/content/parts/9","private","patch_index_out_of_bounds"),
            ("test","/message/content/parts/0","private","patch_test_failed"),
            ("replace","/message/author/role","private","message_identity_patch"),
            ("append","/message/content/parts/0",7,"unsupported_append_type"),
            ("replace","/message/content/missing/key","private","patch_missing_key"),
        ):
            with self.subTest(kind=kind):
                n=self.reader()
                feed(n,{"type":"delta","o":op,"p":path,"v":value})
                self.assertEqual(n.failed,"unsupported_or_invalid_sse")
                self.assertEqual(n.error_details["sse_error_kind"],kind)
                self.assertEqual(n.error_details["sse_event_index"],3)
                trace=json.dumps(n.error_details)
                self.assertNotIn("private",trace)
                self.assertNotIn("secret-op",trace)
                n.feed(b"data: [DONE]\n\n")
                self.assertIsNone(n.result(UID))
                n.fail("later")
                self.assertEqual(n.failed,"unsupported_or_invalid_sse")

    async def test_bad_json_utf8_and_upstream_error_distinct(self):
        for raw,kind in ((b"data: {bad\n\n","invalid_event_json"),
                         (b"data: \xff\n\n","invalid_utf8"),
                         (b'data: {"type":"error","error":"private"}\n\n',"upstream_error_event"),
                         (b'data: {"type":"delta","type":"message"}\n\n',"invalid_event_structure")):
            n=self.reader()
            n.feed(raw)
            self.assertEqual(n.error_details["sse_error_kind"],kind)
            self.assertNotIn("private",json.dumps(n.error_details))

    async def test_identity_change_and_missing_done_fail_closed(self):
        n=self.reader()
        feed(n,{"conversation_id":UID})
        self.assertEqual(n.error_details["sse_error_kind"],"conversation_identity_changed")
        self.assertIsNone(n.result(UID))
        n=self.reader()
        feed(n,{"o":"replace","p":"/message/end_turn","v":True})
        feed(n,{"o":"replace","p":"/message/status","v":"finished_successfully"})
        self.assertIsNone(n.result(UID))

    async def test_private_paths_never_promoted_to_public_answer(self):
        n=self.reader()
        feed(n,{"o":"append","p":"/message/metadata/private","v":"PRIVATE"})
        self.assertEqual(n._live_candidate(UID),(MID,"سلام"))
        self.assertIsNone(n.failed)

    async def test_nonpublic_array_append_is_ignored_and_never_reconstructed(self):
        n=self.reader()
        internal={"conversation_id":CID,"message":{"id":"internal","author":{"role":"assistant"},
            "channel":"analysis","recipient":"all","status":"in_progress","end_turn":False,
            "content":{"content_type":"thoughts"}}}
        feed(n,internal)
        feed(n,{"o":"patch","p":"","v":[
            {"o":"append","p":"/message/content/missing","v":[{"fixture":"not public"}]}]})
        self.assertIsNone(n.failed)
        self.assertNotIn("content",n.messages["internal"])
        self.assertEqual(n.ignored_nonpublic_patches,1)
        self.assertEqual(n._live_candidate(UID),(MID,"سلام"))
        final=snapshot()
        final["message"].update(status="finished_successfully",end_turn=True)
        feed(n,final)
        n.feed(b"data: [DONE]\n\n")
        self.assertEqual(n.result(UID),(CID,"سلام"))

    async def test_opaque_content_cannot_be_promoted_by_channel_patch(self):
        n=self.reader()
        private=snapshot()
        private["message"].update(channel="analysis")
        feed(n,private)
        feed(n,{"o":"replace","p":"/message/channel","v":"final"})
        feed(n,{"o":"add","p":"/message/content","v":{"content_type":"text","parts":["not public"]}})
        feed(n,{"o":"replace","p":"/message/status","v":"finished_successfully"})
        feed(n,{"o":"replace","p":"/message/end_turn","v":True})
        self.assertIsNone(n._live_candidate(UID))
        n.feed(b"data: [DONE]\n\n")
        self.assertEqual(n.error_details["sse_error_kind"],"content_snapshot_unverified")
        self.assertIsNone(n.result(UID))

    async def test_missing_public_array_requires_complete_same_id_snapshot(self):
        n=self.reader()
        feed(n,{"o":"patch","p":"","v":[
            {"o":"append","p":"/message/content/missing","v":["fixture"]}]})
        self.assertIsNone(n.failed)
        self.assertIsNone(n._live_candidate(UID))
        self.assertEqual(n.deferred_content_patches,1)
        final=snapshot()
        final["message"].update(status="finished_successfully",end_turn=True)
        final["message"]["content"]["parts"]=["verified replacement"]
        feed(n,final)
        self.assertEqual(n.recovered_content_snapshots,1)
        n.feed(b"data: [DONE]\n\n")
        self.assertEqual(n.result(UID),(CID,"verified replacement"))

    async def test_unrecovered_or_partial_snapshot_cannot_finish(self):
        for other in (None,"other","partial"):
            n=self.reader()
            feed(n,{"o":"append","p":"/message/content/missing","v":[]})
            if other is not None:
                final=snapshot()
                final["message"].update(status="finished_successfully",end_turn=True)
                if other=="other":final["message"]["id"]="other"
                else:del final["message"]["content"]
                feed(n,final)
            n.feed(b"data: [DONE]\n\n")
            self.assertEqual(n.error_details["sse_error_kind"],"content_snapshot_unverified")
            self.assertIsNone(n.result(UID))

    async def test_private_content_does_not_weaken_identity_checks(self):
        n=self.reader()
        private=snapshot()
        private["message"]["channel"]="analysis"
        feed(n,private)
        feed(n,{"o":"replace","p":"/message/author/role","v":"assistant"})
        self.assertEqual(n.error_details["sse_error_kind"],"message_identity_patch")


    async def test_missing_public_text_append_requires_authoritative_snapshot(self):
        for path in ("/message/content/missing","/message/content/missing/0"):
            n=self.reader()
            feed(n,{"o":"append","p":path,"v":"unverified suffix"})
            self.assertIsNone(n.failed)
            self.assertIsNone(n._live_candidate(UID))
            self.assertEqual(n.deferred_content_patches,1)
            feed(n,{"v":"another unverified suffix"})
            feed(n,{"o":"replace","p":"/message/content/parts/0","v":"not a full snapshot"})
            self.assertIsNone(n._live_candidate(UID))
            final=snapshot()
            final["message"].update(status="finished_successfully",end_turn=True)
            final["message"]["content"]["parts"]=["سلام verified"]
            feed(n,final)
            self.assertEqual(n.recovered_content_snapshots,1)
            n.feed(b"data: [DONE]\n\n")
            self.assertEqual(n.result(UID),(CID,"سلام verified"))

    async def test_missing_public_text_append_keeps_terminal_recovery_eligible_only_after_done(self):
        n=self.reader()
        feed(n,{"o":"append","p":"/message/content/missing","v":"unverified"})
        feed(n,{"o":"replace","p":"/message/status","v":"finished_successfully"})
        feed(n,{"o":"replace","p":"/message/end_turn","v":True})
        self.assertIsNone(n.result(UID))
        self.assertFalse(n.recovery_eligible(UID))
        n.feed(b"data: [DONE]\n\n")
        self.assertEqual(n.error_details["sse_error_kind"],"content_snapshot_unverified")
        self.assertTrue(n.recovery_eligible(UID))
        self.assertFalse(n.recovery_eligible(CID))
        self.assertIsNone(n.result(UID))

    async def test_missing_text_baseline_cannot_bypass_other_patch_guards(self):
        for patch,kind in (
            ({"o":"replace","p":"/message/author/role","v":"assistant"},"message_identity_patch"),
            ({"conversation_id":UID},"conversation_identity_changed"),
            ({"o":"append","p":"/message/status/missing","v":"text"},"patch_parent_type")):
            n=self.reader()
            feed(n,{"o":"append","p":"/message/content/missing","v":"unverified"})
            feed(n,patch)
            n.feed(b"data: [DONE]\n\n")
            self.assertEqual(n.error_details["sse_error_kind"],kind)
            self.assertFalse(n.recovery_eligible(UID))
            self.assertIsNone(n.result(UID))

    async def test_nonpublic_missing_text_is_never_reconstructed(self):
        n=self.reader()
        internal=snapshot()
        internal["message"].update(id="internal",channel="analysis")
        feed(n,internal)
        feed(n,{"o":"append","p":"/message/content/missing","v":"nonpublic fixture"})
        self.assertEqual(n.ignored_nonpublic_patches,1)
        self.assertNotIn("content",n.messages["internal"])
        self.assertEqual(n.deferred_content_patches,0)
        self.assertEqual(n._live_candidate(UID),(MID,"سلام"))
