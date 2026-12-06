import unittest
from unittest.mock import AsyncMock, MagicMock, patch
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
        u.open_menu.assert_awaited_once_with(u.PICKER)
        u.close_menu.assert_not_awaited()

    async def test_rehydration_recovers_once(self):
        u=self.make([ModeUnavailable("not ready"),None])
        with patch("chatgpt_web2api.model_modes.asyncio.sleep", AsyncMock()):
            await u.open_family_menu("fixture")
        self.assertEqual(u.open_menu.await_count,2)
        u.close_menu.assert_awaited_once()

    async def test_persistent_missing_model_fails_closed(self):
        u=self.make([ModeUnavailable("not ready"),ModeUnavailable("not ready")])
        with patch("chatgpt_web2api.model_modes.asyncio.sleep", AsyncMock()):
            with self.assertRaisesRegex(ModeUnavailable,"unavailable after verified reopen"):
                await u.open_family_menu("fixture")
        self.assertEqual(u.open_menu.await_count,2)

    async def test_wrong_effort_is_not_silently_accepted(self):
        u=self.make([None])
        u.js=AsyncMock(side_effect=[{"selected":True,"label":"High"},"High"])
        u.click=AsyncMock(side_effect=ModeUnavailable("missing slider"))
        with self.assertRaises(ModeUnavailable):
            await u.set_effort("instant")
        u.close_menu.assert_awaited_once()
