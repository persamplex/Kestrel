import unittest
from unittest.mock import AsyncMock, MagicMock, patch
from chatgpt_web2api.model_modes import UI, ModeUnavailable

class StateTests(unittest.IsolatedAsyncioTestCase):
    def make(self, values):
        d=MagicMock()
        d._js_strict=AsyncMock(side_effect=values)
        d._cdp=AsyncMock(return_value={})
        return d, UI(d)
    async def test_ready_menu_one_read(self):
        d,u=self.make([{"expanded":False,"position":{"x":20,"y":30}}])
        await u.open_menu("fixture")
        self.assertEqual(d._js_strict.await_count,1)
        self.assertEqual(d._cdp.await_count,2)
    async def test_already_open_no_click(self):
        d,u=self.make([{"expanded":True,"position":{"x":20,"y":30}}])
        await u.open_menu("fixture")
        d._cdp.assert_not_called()
    async def test_covered_control_no_click(self):
        d,u=self.make([{"expanded":False,"position":None}])
        with self.assertRaises(ModeUnavailable):
            await u.open_menu("fixture")
        d._cdp.assert_not_called()
    async def test_hydration_fallback(self):
        d,u=self.make([None,{"expanded":False,"position":{"x":20,"y":30}}])
        with patch("chatgpt_web2api.model_modes.wait_dom",AsyncMock(return_value=True)) as w:
            await u.open_menu("fixture")
            w.assert_awaited_once()
        self.assertEqual(d._js_strict.await_count,2)
        self.assertEqual(d._cdp.await_count,2)
    async def test_missing_control_fails(self):
        d,u=self.make([None])
        with patch("chatgpt_web2api.model_modes.wait_dom",AsyncMock(return_value=False)):
            with self.assertRaises(ModeUnavailable):
                await u.open_menu("fixture")
        d._cdp.assert_not_called()
    async def test_rejected_dispatch_fails(self):
        d,u=self.make([{"expanded":False,"position":{"x":20,"y":30}}])
        d._cdp.return_value={"error":"fixture"}
        with self.assertRaises(ModeUnavailable):
            await u.open_menu("fixture")
