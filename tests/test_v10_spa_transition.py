import unittest
from unittest.mock import AsyncMock,MagicMock,patch
from chatgpt_web2api.spa_navigation import navigate_fresh,NEW_CHAT,TEMPORARY
class Tests(unittest.IsolatedAsyncioTestCase):
    async def case(self,reads,waits,clicks,temporary=True):
        d=MagicMock()
        d._current_conv_id="old"
        d._js_strict=AsyncMock(side_effect=reads)
        with patch("chatgpt_web2api.spa_navigation.archived_draft",return_value=None),patch("chatgpt_web2api.spa_navigation.wait_dom",AsyncMock(side_effect=waits)) as wait,patch("chatgpt_web2api.spa_navigation.click",AsyncMock(side_effect=clicks)) as click:
            result=await navigate_fresh(d,temporary)
            return result,d,wait,click
    async def test_normal_draft_is_intermediate_only(self):
        r,d,w,c=await self.case([{"eligible":True,"document":123.0,"blank":False},False,False,False,True],[True,True],[True,True])
        self.assertTrue(r)
        self.assertEqual(d._current_conv_id,None)
        self.assertEqual([x.args[1] for x in c.await_args_list],[NEW_CHAT,TEMPORARY])
        self.assertIn("temporary-chat",w.await_args_list[0].args[1])
        self.assertIn("textContent",w.await_args_list[1].args[1])
    async def test_restored_temporary_draft_rejected(self):
        r,d,w,c=await self.case([{"eligible":True,"document":123.0,"blank":False},False,True,False],[False],[True])
        self.assertFalse(r);self.assertEqual(d._current_conv_id,"old")
    async def test_blank_temporary_reused(self):
        r,d,w,c=await self.case([{"eligible":True,"document":123.0,"blank":True}],[],[])
        self.assertTrue(r);c.assert_not_called();self.assertEqual(d._js_strict.await_count,1)
    async def test_unsafe_page_rejected(self):
        r,d,w,c=await self.case([{"eligible":False,"document":123.0,"blank":False}],[],[])
        self.assertFalse(r);c.assert_not_called()
    async def test_invalid_combined_probe_fails_closed(self):
        for state in (True, None, {"eligible":True,"document":True,"blank":True}):
            r,d,w,c=await self.case([state],[],[])
            self.assertFalse(r);c.assert_not_called()
            self.assertEqual(d._current_conv_id,"old")
    async def test_normal_chat_still_requires_empty_composer(self):
        r,d,w,c=await self.case([{"eligible":True,"document":123.0,"blank":False},False,False],[False],[True],temporary=False)
        self.assertFalse(r)
        self.assertIn("textContent",w.await_args_list[0].args[1])

class PreservedDraftTests(unittest.IsolatedAsyncioTestCase):
    async def test_unmatched_draft_not_modified(self):
        from chatgpt_web2api.spa_navigation import clear_preserved_temporary_draft
        d=MagicMock()
        d._js_strict=AsyncMock(return_value=False)
        d._cdp=AsyncMock()
        self.assertFalse(await clear_preserved_temporary_draft(d,123.0,"archived"))
        d._cdp.assert_not_called()

    async def test_selection_mismatch_never_deletes(self):
        from chatgpt_web2api.spa_navigation import clear_preserved_temporary_draft
        d=MagicMock()
        d._js_strict=AsyncMock(side_effect=[True,True,False])
        d._cdp=AsyncMock(return_value={})
        self.assertFalse(await clear_preserved_temporary_draft(d,123.0,"archived"))
        self.assertEqual([x.args[1]["key"] for x in d._cdp.await_args_list],["a","a"])

    async def test_confirmed_draft_cleared(self):
        from chatgpt_web2api.spa_navigation import clear_preserved_temporary_draft
        d=MagicMock()
        d._js_strict=AsyncMock(return_value=True)
        d._cdp=AsyncMock(return_value={})
        with patch("chatgpt_web2api.spa_navigation.wait_dom",AsyncMock(return_value=True)):
            self.assertTrue(await clear_preserved_temporary_draft(d,123.0,"archived"))
        self.assertEqual([x.args[1]["key"] for x in d._cdp.await_args_list],["a","a","Backspace","Backspace"])
