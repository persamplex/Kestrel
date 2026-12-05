import unittest
from unittest.mock import AsyncMock,MagicMock,patch
from chatgpt_web2api.api_server import APIServer
class Tests(unittest.IsolatedAsyncioTestCase):
    def make(self):
        s=MagicMock()
        s._request_count=1;s._recovery.dirty=False
        s._breakers.first_open.return_value=None
        s._driver._js_strict=AsyncMock(return_value=True)
        s._driver.navigate_new_chat=AsyncMock()
        s._warm_state.record=AsyncMock()
        return s
    async def run_prepare(self,s,nav,archive=None):
        with patch("chatgpt_web2api.dom_wait.wait_dom",AsyncMock(return_value=True)),patch("chatgpt_web2api.spa_navigation.navigate_fresh",nav),patch("chatgpt_web2api.spa_navigation.archived_draft",return_value=archive),patch("chatgpt_web2api.model_modes.UI") as ui:
            ui.return_value.set_effort=AsyncMock();ui.return_value.unpersonalized=AsyncMock()
            await APIServer._prepare_warm_shadow(s,"instant",1)
            return ui
    async def test_idle_warm_keeps_checks(self):
        s=self.make()
        ui=await self.run_prepare(s,AsyncMock(return_value=True))
        ui.return_value.set_effort.assert_awaited_once()
        ui.return_value.unpersonalized.assert_awaited_once()
        s._warm_state.record.assert_awaited_once()
    async def test_queued_during_navigation_defers_checks(self):
        s=self.make()
        async def nav(*args):
            s._request_count=2
            return True
        ui=await self.run_prepare(s,AsyncMock(side_effect=nav))
        ui.assert_not_called()
        s._warm_state.record.assert_awaited_once()
    async def test_exact_archived_draft_allows_startup_preparation(self):
        s=self.make();s._driver._js_strict.side_effect=[False,123.0,True]
        nav=AsyncMock(return_value=True)
        ui=await self.run_prepare(s,nav,"saved")
        nav.assert_awaited_once()
        ui.return_value.unpersonalized.assert_awaited_once()
    async def test_unknown_draft_rejected(self):
        s=self.make();s._driver._js_strict.side_effect=[False,123.0,False]
        nav=AsyncMock(return_value=True)
        ui=await self.run_prepare(s,nav,"saved")
        nav.assert_not_called();ui.assert_not_called()
        s._warm_state.record.assert_not_called()
    async def test_dirty_session_rejected(self):
        s=self.make();s._recovery.dirty=True
        nav=AsyncMock(return_value=True)
        await self.run_prepare(s,nav)
        nav.assert_not_called()
