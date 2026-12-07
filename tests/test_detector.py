import asyncio
import json
import unittest
from unittest.mock import AsyncMock, patch
from chatgpt_web2api.completion_detector import CompletionDetector

class Driver:
    def __init__(self, frames):
        self.frames = iter(frames)

    async def _js_strict(self, script):
        if 't.slice' in script:
            return '{"text":""}'
        return json.dumps(next(self.frames))

class DetectorTest(unittest.IsolatedAsyncioTestCase):
    async def collect(self, frames, timeout=5):
        d = CompletionDetector(Driver(frames))
        with patch("chatgpt_web2api.completion_detector.asyncio.sleep", new=AsyncMock()):
            return [c.delta async for c in d.stream_until_complete(initial_count=0,
                timeout=timeout, turn_anchor=None, dom_baseline={"keys":["old"],"path":"/"},
                prompt="question")]

    def frame(self, text, state="streaming"):
        return dict(text=text,state=state,key="new",path="/c/fixture")

    async def test_stream(self):
        for answer in ["15","سلام دنیا","a"*8000,"# Title\n\n```py\nprint(15)\n```"]:
            frames = [{},self.frame(""), self.frame(answer[:2]),self.frame(answer[:2]),self.frame(answer,"complete")]
            self.assertEqual("".join(await self.collect(frames)),answer)

    async def test_rewrite(self):
        with self.assertRaisesRegex(RuntimeError,"changed"):
            await self.collect([self.frame("old"),self.frame("new","complete")])

    async def test_navigation(self):
        with self.assertRaisesRegex(RuntimeError,"active conversation"):
            await self.collect([{"error":"active conversation changed"}])

    async def test_timeout(self):
        from chatgpt_web2api.cdp_driver import GenerationStuckError
        with self.assertRaises(GenerationStuckError):
            await self.collect([],0)

    async def test_captured_id_resolves_without_dom_match(self):
        from types import SimpleNamespace
        driver = Driver([{"keyed":True}]*6)
        anchor = SimpleNamespace(captured_user_message_id="current-message")
        driver._get_live_conversation_id_best_effort = AsyncMock(return_value="conv")
        driver._fetch_text_for_turn = AsyncMock(return_value=SimpleNamespace(
            status="matched", text="8 + 7 = 15."))
        detector = CompletionDetector(driver)
        with patch("chatgpt_web2api.completion_detector.asyncio.sleep", new=AsyncMock()), patch(
            "chatgpt_web2api.completion_detector.time", monotonic=iter(range(100)).__next__):
            chunks = [c.delta async for c in detector.stream_until_complete(
                initial_count=0,timeout=60,turn_anchor=anchor, prompt="[User]\nWhat is 8+7?",
                dom_baseline={"keys":[],"path":"/"})]
        self.assertEqual(chunks,["8 + 7 = 15."])
        driver._fetch_text_for_turn.assert_awaited_once_with("conv",anchor)
        self.assertEqual(detector.completed_path,"/c/conv")

    async def test_buffered_rewrite_keeps_only_final_correlated_text(self):
        from types import SimpleNamespace
        driver=Driver([self.frame("json\\npartial"),self.frame("rendered","complete")])
        anchor=SimpleNamespace(captured_user_message_id="current-message")
        driver._get_live_conversation_id_best_effort=AsyncMock(return_value="fixture")
        final=json.dumps({"content":"answer","tool_calls":[]})
        driver._fetch_text_for_turn=AsyncMock(return_value=SimpleNamespace(status="matched",text=final))
        detector=CompletionDetector(driver)
        with patch("chatgpt_web2api.completion_detector.asyncio.sleep",new=AsyncMock()):
            chunks=[c async for c in detector.stream_until_complete(initial_count=0,timeout=5,
                turn_anchor=anchor,dom_baseline={"keys":["old"],"path":"/"},prompt="question",buffered=True)]
        self.assertEqual(chunks,[])
        self.assertEqual(detector.last_dom_text,final)
        self.assertEqual(detector.completed_path,"/c/fixture")
        driver._fetch_text_for_turn.assert_awaited_once_with("fixture",anchor)
