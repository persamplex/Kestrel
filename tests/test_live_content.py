import asyncio
import json
import unittest

from chatgpt_web2api.live_content import ContentStream
from chatgpt_web2api.network_reply import NetworkReply
from chatgpt_web2api.json_bridge import BridgeError

CID = "00000000-0000-0000-0000-000000000001"
UID = "00000000-0000-0000-0000-000000000002"


class ContentProjectionTests(unittest.TestCase):
    def test_fragmented_unicode_escape_and_tool_fields(self):
        value = {"content": "سلام \n \"quoted\" 😀 \\ end", "tool_calls": [{"function": {"arguments": "secret-args"}}]}
        raw = json.dumps(value, ensure_ascii=True)
        s = ContentStream()
        for c in raw:
            s.emitted += s.feed(c)
        self.assertEqual(s.emitted, value["content"])
        self.assertEqual(s.remaining(value["content"]), "")
        self.assertNotIn("secret-args", s.emitted)

    def test_no_live_tool_arguments_or_unknown_order(self):
        for raw in ('{"content":null,"tool_calls":[{"function":{"arguments":"secret"}}]}',
                    '{"tool_calls":[],"content":"later"}',
                    'prefix {"content":"later"}'):
            s = ContentStream()
            for c in raw:
                s.emitted += s.feed(c)
            self.assertEqual(s.emitted, "")

    def test_final_content_mismatch_fails(self):
        s = ContentStream()
        s.emitted += s.feed('{"content":"hello')
        with self.assertRaises(BridgeError):
            s.remaining("rewritten")

    def test_plain_text(self):
        s = ContentStream(plain=True)
        s.emitted += s.feed("سلام ")
        self.assertEqual(s.remaining("سلام جهان"), "جهان")


class LiveNetworkTests(unittest.IsolatedAsyncioTestCase):
    def feed(self,n,obj):
        n.feed(("data: "+json.dumps(obj)+"\n\n").encode())

    def message(self, mid, content, channel="final", done=False):
        return {"conversation_id":CID,"message":{"id":mid,"author":{"role":"assistant"},
            "channel":channel,"recipient":"all","status":"finished_successfully" if done else "in_progress",
            "end_turn":done,"content":{"content_type":"text","parts":[content]}}}

    async def test_delta_before_done_and_reasoning_excluded(self):
        n = NetworkReply(CID)
        n.started = True
        self.feed(n,{"type":"input_message","input_message":{"id":UID},"conversation_id":CID})
        self.feed(n,self.message("reason","private","analysis"))
        self.feed(n,self.message("answer","hel"))
        it = n.updates(UID,timeout=2,live=True)
        self.assertEqual(await anext(it),"hel")
        self.assertFalse(n.done)
        self.feed(n,{"p":"/message/content/parts/0","o":"append","v":"lo"})
        self.assertEqual(await anext(it),"lo")
        self.feed(n,self.message("answer","hello!",done=True))
        n.feed(b"data: [DONE]\n\n")
        with self.assertRaises(StopAsyncIteration):
            await anext(it)
        self.assertEqual(n.result(UID),(CID,"hello!"))

    async def test_rewritten_live_content_fails(self):
        n=NetworkReply(CID)
        n.started=True
        self.feed(n,self.message("answer","first"))
        it=n.updates(UID,timeout=2,live=True)
        self.assertEqual(await anext(it),"first")
        self.feed(n,self.message("answer","different",done=True))
        n.feed(b"data: [DONE]\n\n")
        with self.assertRaises(StopAsyncIteration):
            await anext(it)
        self.assertEqual(n.failed,"live_answer_changed")
        self.assertIsNone(n.result(UID))
