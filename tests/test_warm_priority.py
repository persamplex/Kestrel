"""Foreground-first warm scheduling tests; no network or browser access."""
import asyncio
import unittest
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from chatgpt_web2api.api_server import APIServer


@asynccontextmanager
async def fake_mutation_lock(*args, **kwargs):
    yield


class WarmPriorityTests(unittest.IsolatedAsyncioTestCase):
    def make_scheduler(self):
        return SimpleNamespace(
            _request_queue=asyncio.Lock(),
            _request_count=1,
            _warm_idle_seconds=0.04,
            _kestrel=SimpleNamespace(inflight=0),
            _cdp_port=9222,
            _prepare_warm_shadow=AsyncMock(),
        )

    async def test_foreground_arrival_during_grace_avoids_background_lock(self):
        server=self.make_scheduler()
        with patch("chatgpt_web2api.api_server.MutationLock", fake_mutation_lock):
            task=asyncio.create_task(APIServer._warm_shadow(server,"instant",1))
            await asyncio.sleep(0)
            self.assertFalse(server._request_queue.locked())
            server._request_count=2
            server._kestrel.inflight=1
            async with server._request_queue:
                pass
            await task
        server._prepare_warm_shadow.assert_not_awaited()

    async def test_idle_service_still_prepares(self):
        server=self.make_scheduler()
        with patch("chatgpt_web2api.api_server.MutationLock", fake_mutation_lock):
            await APIServer._warm_shadow(server,"instant",1)
        server._prepare_warm_shadow.assert_awaited_once_with("instant",1)

    async def test_busy_queue_never_enqueues_speculation(self):
        server=self.make_scheduler()
        server._warm_idle_seconds=0
        async with server._request_queue:
            with patch("chatgpt_web2api.api_server.MutationLock",fake_mutation_lock):
                await asyncio.wait_for(APIServer._warm_shadow(server,"instant",1),0.2)
        server._prepare_warm_shadow.assert_not_awaited()

    async def test_cancel_during_grace_leaves_queue_unlocked(self):
        server=self.make_scheduler()
        task=asyncio.create_task(APIServer._warm_shadow(server,"instant",1))
        await asyncio.sleep(0)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(server._request_queue.locked())
        server._prepare_warm_shadow.assert_not_awaited()

    def make_preflight(self):
        s=MagicMock()
        s._request_count=1
        s._recovery.dirty=False
        s._breakers.first_open.return_value=None
        s._driver._js_strict=AsyncMock(return_value=True)
        s._driver.navigate_new_chat=AsyncMock()
        s._warm_state.record=AsyncMock()
        return s

    async def test_foreground_arrival_in_read_only_wait_abandons_before_navigation(self):
        s=self.make_preflight()
        async def waiter(*args,**kwargs):
            s._request_count=2
            return True
        with patch("chatgpt_web2api.dom_wait.wait_dom",AsyncMock(side_effect=waiter)), patch("chatgpt_web2api.spa_navigation.navigate_fresh",AsyncMock()) as nav:
            await APIServer._prepare_warm_shadow(s,"instant",1)
        nav.assert_not_awaited()
        s._driver._js_strict.assert_not_awaited()
        s._driver.navigate_new_chat.assert_not_awaited()
        s._warm_state.record.assert_not_awaited()

    async def test_foreground_arrival_during_safe_read_abandons_before_navigation(self):
        s=self.make_preflight()
        async def read(*args,**kwargs):
            s._request_count=2
            return True
        s._driver._js_strict.side_effect=read
        with patch("chatgpt_web2api.dom_wait.wait_dom",AsyncMock(return_value=True)), patch("chatgpt_web2api.spa_navigation.navigate_fresh",AsyncMock()) as nav:
            await APIServer._prepare_warm_shadow(s,"instant",1)
        nav.assert_not_awaited()
        s._warm_state.record.assert_not_awaited()

    async def test_arrival_after_model_operation_keeps_navigation_record(self):
        s=self.make_preflight()
        async def model(*args,**kwargs):
            s._request_count=2
        with patch("chatgpt_web2api.dom_wait.wait_dom",AsyncMock(return_value=True)), patch("chatgpt_web2api.spa_navigation.navigate_fresh",AsyncMock(return_value=True)), patch("chatgpt_web2api.model_modes.UI") as ui:
            ui.return_value.set_effort=AsyncMock(side_effect=model)
            ui.return_value.unpersonalized=AsyncMock()
            await APIServer._prepare_warm_shadow(s,"instant",1)
            ui.return_value.set_effort.assert_awaited_once_with("instant")
            ui.return_value.unpersonalized.assert_not_awaited()
        s._warm_state.record.assert_awaited_once_with(s._driver,"instant")


if __name__=="__main__":
    unittest.main()
