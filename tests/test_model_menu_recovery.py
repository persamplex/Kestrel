import unittest
from unittest.mock import AsyncMock, MagicMock
from chatgpt_web2api.model_modes import UI, ModeUnavailable

class MenuRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def make(self, results):
        u=UI(MagicMock())
        u.open_menu=AsyncMock()
        u.wait=AsyncMock(side_effect=results)
        u.close_menu=AsyncMock()
        return u

    async def test_ready_menu_no_retry(self):
        u=self.make([None])
        await u.open_family_menu("fixture")
        u.open_menu.assert_awaited_once_with(u.PICKER,"fixture")
        u.close_menu.assert_not_awaited()

    async def test_rehydration_recovers_once_only_when_closed(self):
        u=self.make([ModeUnavailable("not ready"),None])
        u.js=AsyncMock(return_value=True)
        await u.open_family_menu("fixture")
        self.assertEqual(u.open_menu.await_count,2)
        u.close_menu.assert_not_awaited()

    async def test_persistent_missing_model_fails_closed(self):
        u=self.make([ModeUnavailable("not ready"),ModeUnavailable("not ready")])
        u.js=AsyncMock(return_value=True)
        with self.assertRaisesRegex(ModeUnavailable,"unavailable after verified reopen"):
            await u.open_family_menu("fixture")
        self.assertEqual(u.open_menu.await_count,2)

    async def test_open_or_unknown_menu_not_toggled_again(self):
        u=self.make([ModeUnavailable("not ready"),None])
        u.js=AsyncMock(return_value=False)
        await u.open_family_menu("fixture")
        u.open_menu.assert_awaited_once()
        self.assertEqual(u.wait.await_args.kwargs["timeout"],4.4)

    async def test_wrong_effort_is_not_silently_accepted(self):
        u=self.make([None])
        u.select_radio=AsyncMock()
        u.open_power=AsyncMock(side_effect=ModeUnavailable("missing slider"))
        u.js=AsyncMock(return_value=False)
        with self.assertRaises(ModeUnavailable):
            await u.set_effort("instant")
        u.close_menu.assert_awaited_once()

    async def test_already_correct_effort_no_slider_action(self):
        u=self.make([None])
        u.select_radio=AsyncMock()
        u.open_power=AsyncMock()
        u.js=AsyncMock(return_value=True)
        await u.set_effort("instant")
        u.open_power.assert_not_awaited()
        u.close_menu.assert_awaited_once()
