"""Navigation-only warm preparation: do not touch user preferences speculatively."""
import os
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
from chatgpt_web2api.api_server import APIServer

class NavigationOnlyWarmTests(unittest.IsolatedAsyncioTestCase):
    def make_server(self):
        s=MagicMock()
        s._request_count=1
        s._recovery.dirty=False
        s._breakers.first_open.return_value=None
        s._driver._js_strict=AsyncMock(return_value=True)
        s._driver.navigate_new_chat=AsyncMock()
        s._warm_state.record=AsyncMock()
        return s

    async def prepare(self,s,nav_only,nav_result=True):
        with patch.dict(os.environ,{"KESTREL_WARM_NAV_ONLY":nav_only,"W2A_WARM_FULL_NAVIGATION":"0"}), patch("chatgpt_web2api.dom_wait.wait_dom",AsyncMock(return_value=True)), patch("chatgpt_web2api.spa_navigation.navigate_fresh",AsyncMock(return_value=nav_result)), patch("chatgpt_web2api.model_modes.UI") as ui:
            ui.return_value.set_effort=AsyncMock()
            ui.return_value.unpersonalized=AsyncMock()
            await APIServer._prepare_warm_shadow(s,"instant",1)
            return ui

    async def test_navigation_only_records_blank_without_speculative_preference_changes(self):
        s=self.make_server()
        ui=await self.prepare(s,"1")
        ui.assert_not_called()
        s._warm_state.record.assert_awaited_once_with(s._driver,"instant")

    async def test_navigation_only_full_fallback_retains_guarded_navigation(self):
        s=self.make_server()
        ui=await self.prepare(s,"1",False)
        ui.assert_not_called()
        s._driver.navigate_new_chat.assert_awaited_once_with(temporary=True,force_full=True)
        s._warm_state.record.assert_awaited_once_with(s._driver,"instant")

    async def test_opt_out_preserves_existing_warm_checks(self):
        s=self.make_server()
        ui=await self.prepare(s,"0")
        ui.return_value.set_effort.assert_awaited_once_with("instant")
        ui.return_value.unpersonalized.assert_awaited_once()

    async def test_unsafe_ui_cannot_be_warmed(self):
        s=self.make_server()
        s._driver._js_strict.return_value=False
        ui=await self.prepare(s,"1")
        ui.assert_not_called()
        s._driver.navigate_new_chat.assert_not_awaited()
        s._warm_state.record.assert_not_awaited()

if __name__=="__main__":
    unittest.main()
