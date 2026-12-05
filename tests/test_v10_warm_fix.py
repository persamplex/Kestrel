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
    async def test_fallback_prepares(self):
        s=self.make()
        with patch("chatgpt_web2api.dom_wait.wait_dom",AsyncMock(return_value=True)),patch("chatgpt_web2api.spa_navigation.navigate_fresh",AsyncMock(return_value=False)),patch("chatgpt_web2api.model_modes.UI") as ui:
            ui.return_value.set_effort=AsyncMock();ui.return_value.unpersonalized=AsyncMock()
            await APIServer._prepare_warm_shadow(s,"instant",1)
            s._driver.navigate_new_chat.assert_awaited_once_with(temporary=True,force_full=True)
            ui.return_value.unpersonalized.assert_awaited_once()
            s._warm_state.record.assert_awaited_once()
    async def test_spa_success_no_reload(self):
        s=self.make()
        with patch("chatgpt_web2api.dom_wait.wait_dom",AsyncMock(return_value=True)),patch("chatgpt_web2api.spa_navigation.navigate_fresh",AsyncMock(return_value=True)),patch("chatgpt_web2api.model_modes.UI") as ui:
            ui.return_value.set_effort=AsyncMock();ui.return_value.unpersonalized=AsyncMock()
            await APIServer._prepare_warm_shadow(s,"instant",1)
            s._driver.navigate_new_chat.assert_not_called()
            s._warm_state.record.assert_awaited_once()
    async def test_unsafe_ui(self):
        s=self.make();s._driver._js_strict.return_value=False
        with patch("chatgpt_web2api.dom_wait.wait_dom",AsyncMock(return_value=True)),patch("chatgpt_web2api.spa_navigation.navigate_fresh",AsyncMock(return_value=False)) as nav:
            await APIServer._prepare_warm_shadow(s,"instant",1)
            nav.assert_not_called();s._driver.navigate_new_chat.assert_not_called()
    async def test_dirty(self):
        s=self.make();s._recovery.dirty=True
        await APIServer._prepare_warm_shadow(s,"instant",1)
        s._driver.navigate_new_chat.assert_not_called()
