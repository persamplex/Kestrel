import unittest
from unittest.mock import AsyncMock, MagicMock, patch
from chatgpt_web2api.model_modes import UI, ModeUnavailable

class FusedVerification(unittest.IsolatedAsyncioTestCase):
    def make_ui(self):
        d=MagicMock()
        d.on_temporary_page=AsyncMock(return_value=True)
        ui=UI(d)
        ui.open_menu=AsyncMock()
        ui.close_menu=AsyncMock()
        ui.wait=AsyncMock()
        ui.click=AsyncMock()
        ui.js=AsyncMock()
        return ui,d

    async def test_ready_read_avoids_wait(self):
        ui,_=self.make_ui()
        ui.js.return_value=False
        self.assertIs(await ui.read_ready("target","read"),False)
        ui.wait.assert_not_awaited()

    async def test_missing_control_waits_and_rereads(self):
        ui,_=self.make_ui()
        ui.js.side_effect=[None,True]
        self.assertIs(await ui.read_ready("target","read"),True)
        ui.wait.assert_awaited_once_with("target")

    async def test_missing_control_fails_closed(self):
        ui,_=self.make_ui()
        ui.js.return_value=None
        with self.assertRaises(ModeUnavailable):
            await ui.read_ready("target","read")

    async def test_selected_model_is_verified_live(self):
        ui,_=self.make_ui()
        ui.js.return_value={"selected":True,"label":"Instant"}
        with patch.dict("os.environ",{"KESTREL_FUSED_VERIFICATION":"1"}):
            await ui.set_effort("instant")
        ui.js.assert_awaited_once()
        ui.wait.assert_not_awaited()
        ui.close_menu.assert_awaited_once()
        ui.click.assert_not_awaited()

    async def test_selected_privacy_still_checks_temporary_page(self):
        ui,d=self.make_ui()
        ui.js.return_value=True
        with patch.dict("os.environ",{"KESTREL_FUSED_VERIFICATION":"1"}):
            await ui.unpersonalized()
        self.assertEqual(d.on_temporary_page.await_count,2)
        ui.js.assert_awaited_once()
        ui.wait.assert_not_awaited()
        ui.close_menu.assert_awaited_once()

    async def test_changed_privacy_reverified(self):
        ui,d=self.make_ui()
        ui.js.return_value=False
        with patch.dict("os.environ",{"KESTREL_FUSED_VERIFICATION":"1"}):
            await ui.unpersonalized()
        ui.click.assert_awaited_once()
        ui.wait.assert_awaited_once()
        self.assertIn("aria-checked",ui.wait.await_args.args[0])
        self.assertEqual(d.on_temporary_page.await_count,2)

    async def test_privacy_change_verification_failure_propagates(self):
        ui,d=self.make_ui()
        ui.js.return_value=False
        ui.wait.side_effect=ModeUnavailable("not confirmed")
        with patch.dict("os.environ",{"KESTREL_FUSED_VERIFICATION":"1"}):
            with self.assertRaises(ModeUnavailable):
                await ui.unpersonalized()
        ui.close_menu.assert_awaited_once()

    async def test_lost_temporary_page_fails_closed(self):
        ui,d=self.make_ui()
        d.on_temporary_page.side_effect=[True,False]
        ui.js.return_value=True
        with patch.dict("os.environ",{"KESTREL_FUSED_VERIFICATION":"1"}):
            with self.assertRaises(ModeUnavailable):
                await ui.unpersonalized()
