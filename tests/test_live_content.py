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

    def test_wrappers_fragmented_before_completion(self):
        value={"content":"سلام \n quoted \" 😀", "tool_calls":[{"function":{"arguments":"secret-args"}}]}
        raw=json.dumps(value,ensure_ascii=True)
        for tag in ("answer","output","result","response","json","escape","ANSWER"):
            for label in ("","JSON:\n","ChatGPT said:\nJSON\n"):
                prefix=label+"<"+tag+">"
                suffix="</"+tag+">"
                with self.subTest(prefix=prefix):
                    self.check_wrapped(prefix,raw,suffix,value,"tagged_json")
        fence=chr(96)*3
        for prefix,suffix,shape in (
            ("\ufeff\u200e","\u200f","object"),
            ("JSON: ","","json_label"),
            ("ChatGPT said:\nJSON\n","","json_label"),
            (fence+"json\n","\n"+fence,"json_fence"),
            ("\ufeffJSON\n"+fence+"JSON\r\n","\n"+fence,"json_fence"),
            (fence+"\n","\n"+fence,"json_fence"),
        ):
            with self.subTest(prefix=prefix):
                self.check_wrapped(prefix,raw,suffix,value,shape)

    def check_wrapped(self,prefix,raw,suffix,value,shape):
        from chatgpt_web2api.json_bridge import reply_object
        wire=prefix+raw+suffix
        self.assertEqual(reply_object(wire),value)
        p=ContentStream()
        split=len(prefix)+raw.index(', "tool_calls"')
        for c in wire[:split]:
            p.emitted+=p.feed(c)
        self.assertEqual(p.emitted,value["content"])
        self.assertEqual(p.wrapper,shape)
        for c in wire[split:]:
            p.emitted+=p.feed(c)
        self.assertEqual(p.emitted,value["content"])
        self.assertEqual(p.remaining(value["content"]),"")

    def test_unknown_wrappers_and_non_content_never_stream(self):
        for wire in ('<unknown>{"content":"secret"}</unknown>',
                     '<answer attr="x">{"content":"secret"}</answer>',
                     '<answer><json>{"content":"secret"}</json></answer>',
                     'prefix {"content":"secret"}',
                     '<answer>{"tool_calls":[{"content":"secret"}],"content":"late"}</answer>',
                     '<answer>{"content":null,"tool_calls":[{"content":"secret"}]}</answer>'):
            p=ContentStream()
            for c in wire:
                p.emitted+=p.feed(c)
            self.assertEqual(p.emitted,"",wire)

    def test_rebase_before_any_visible_content(self):
        p=ContentStream()
        self.assertEqual(p.feed('{"'),"")
        p.emitted+=p.rebase('<answer>{"content":"hello')
        self.assertEqual(p.emitted,"hello")
        p.emitted+=p.feed(' world","tool_calls":[]}</answer>')
        self.assertEqual(p.remaining("hello world"),"")
        self.assertEqual(p.emitted,"hello world")

    def test_rebase_compatible_content_and_escaped_representation(self):
        p=ContentStream()
        p.emitted+=p.feed('{"content":"سلام')
        p.emitted+=p.rebase('<answer>{"content":"\\u0633\\u0644\\u0627\\u0645 world')
        self.assertEqual(p.emitted,"سلام world")
        p.emitted+=p.feed('!","tool_calls":[{"function":{"arguments":"secret"}}]}</answer>')
        self.assertEqual(p.emitted,"سلام world!")
        self.assertEqual(p.remaining(p.emitted),"")

    def test_rebase_shorter_prefix_can_catch_up(self):
        p=ContentStream()
        p.emitted+=p.feed('{"content":"hello')
        self.assertEqual(p.rebase('{"content":"he'),"")
        self.assertEqual(p.feed('ll'),"")
        p.emitted+=p.feed('o world')
        self.assertEqual(p.emitted,"hello world")

    def test_rebase_conflict_frozen_until_verified_or_rebased(self):
        p=ContentStream()
        p.emitted+=p.feed('{"content":"hello')
        self.assertEqual(p.rebase('{"content":"wrong'),"")
        self.assertTrue(p.disabled)
        self.assertEqual(p.feed(' more'),"")
        with self.assertRaises(BridgeError):
            p.remaining("wrong more")
        self.assertEqual(p.remaining("hello final")," final")
        p.emitted+=p.rebase('{"content":"hello again')
        self.assertEqual(p.emitted,"hello again")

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

    async def test_public_event_boundaries_preserved_in_coalesced_network_packet(self):
        n=NetworkReply(CID)
        n.started=True
        n.preserve_live_boundaries=True
        def packet(*events):
            n.feed(("".join("data: "+json.dumps(x)+"\n\n" for x in events)).encode())
        packet(self.message("private","excluded","analysis"),
               self.message("answer","hel"),
               {"p":"/message/content/parts/0","o":"append","v":"lo"},
               {"p":"/message/content/parts/0","o":"append","v":" world"})
        it=n.updates(UID,timeout=2,live=True,revisions=True)
        self.assertEqual([(await anext(it)).text for _ in range(3)],["hel","lo"," world"])
        self.assertFalse(n.done)
        self.feed(n,self.message("answer","hello world!",done=True))
        n.feed(b"data: [DONE]\n\n")
        with self.assertRaises(StopAsyncIteration):await anext(it)
        self.assertEqual(n.result(UID),(CID,"hello world!"))
        self.assertEqual(n.public_event_updates,4)

    async def test_public_boundary_queue_drops_superseded_offsets(self):
        n=NetworkReply(CID)
        n.started=True;n.preserve_live_boundaries=True
        self.feed(n,self.message("answer","hello"))
        it=n.updates(UID,timeout=2,live=True,revisions=True)
        self.assertEqual((await anext(it)).text,"hello")
        self.feed(n,self.message("answer","hello stale"))
        self.feed(n,self.message("answer","hello","analysis"))
        self.feed(n,self.message("new","hello revised"))
        update=await anext(it)
        self.assertEqual(update.text,"hello revised")
        self.assertTrue(update.replace)
        self.feed(n,self.message("new","hello revised!",done=True))
        n.feed(b"data: [DONE]\n\n")
        with self.assertRaises(StopAsyncIteration):await anext(it)
        self.assertEqual(n.result(UID),(CID,"hello revised!"))

    async def test_public_boundary_queue_never_drains_unverified_terminal(self):
        n=NetworkReply(CID)
        n.started=True;n.preserve_live_boundaries=True
        self.feed(n,self.message("answer","hello"))
        self.feed(n,{"type":"input_message","input_message":{"id":CID},"conversation_id":CID})
        self.feed(n,self.message("answer","hello!",done=True))
        n.feed(b"data: [DONE]\n\n")
        self.assertEqual([x async for x in n.updates(UID,timeout=2,live=True,revisions=True)],[])
        self.assertIsNone(n.result(UID))

    async def test_revision_mode_keeps_original_sse_until_done(self):
        n=NetworkReply(CID)
        n.started=True
        self.feed(n,self.message("answer",'{"'))
        it=n.updates(UID,timeout=2,live=True,revisions=True)
        first=await anext(it)
        self.assertEqual(first.text,'{"')
        self.assertFalse(first.replace)
        self.feed(n,self.message("answer",'<answer>{"content":"hello'))
        update=await anext(it)
        self.assertTrue(update.replace)
        self.assertEqual(update.text,'<answer>{"content":"hello')
        self.feed(n,{"p":"/message/content/parts/0","o":"append","v":" world"})
        update=await anext(it)
        self.assertEqual(update.text," world")
        self.assertFalse(update.replace)
        self.feed(n,self.message("answer",'<answer>{"content":"hello world","tool_calls":[]}</answer>',done=True))
        n.feed(b"data: [DONE]\n\n")
        with self.assertRaises(StopAsyncIteration):
            await anext(it)
        self.assertIsNone(n.failed)
        self.assertEqual(n.result(UID),(CID,'<answer>{"content":"hello world","tool_calls":[]}</answer>'))

    async def test_revision_mode_candidate_disappears_then_returns(self):
        n=NetworkReply(CID)
        n.started=True
        self.feed(n,self.message("answer","hello"))
        it=n.updates(UID,timeout=2,live=True,revisions=True)
        self.assertEqual((await anext(it)).text,"hello")
        self.feed(n,self.message("answer","private","analysis"))
        self.feed(n,self.message("new","hello world"))
        change=await anext(it)
        self.assertTrue(change.replace)
        self.assertEqual(change.text,"hello world")
        self.feed(n,self.message("new","hello world!",done=True))
        n.feed(b"data: [DONE]\n\n")
        with self.assertRaises(StopAsyncIteration):
            await anext(it)
        self.assertEqual(n.result(UID),(CID,"hello world!"))

    async def test_revision_mode_terminal_identity_still_strict(self):
        n=NetworkReply(CID)
        n.started=True
        self.feed(n,self.message("answer","hello"))
        it=n.updates(UID,timeout=2,live=True,revisions=True)
        await anext(it)
        self.feed(n,{"type":"input_message","input_message":{"id":CID},"conversation_id":CID})
        self.feed(n,self.message("answer","hello",done=True))
        n.feed(b"data: [DONE]\n\n")
        with self.assertRaises(StopAsyncIteration):
            await anext(it)
        self.assertEqual(n.failed,"input_identity_mismatch")
        self.assertIsNone(n.result(UID))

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
