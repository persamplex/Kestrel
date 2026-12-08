"""Target-scoped background lease contract; no account or external browser."""
import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from chatgpt_web2api.model_modes import ForegroundUnavailable
from chatgpt_web2api.rest_owned_pool import BackgroundGate, OwnedDriverBrowser


def driver(target):
    d = MagicMock()
    d.target_id = target
    d.has_owned_target = True
    d._ws = object()
    d._foreground_lease = None

    async def command(method, params, **kwargs):
        assert kwargs["_retry"] is False
        if method == "Target.getTargetInfo":
            return {"result": {"targetInfo": {"targetId": target, "type": "page"}}}
        if method == "Emulation.setFocusEmulationEnabled":
            assert params == {"enabled": True}
            return {"result": {}}
        raise AssertionError(method)

    d._cdp = AsyncMock(side_effect=command)
    return d


class BackgroundGateTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.guard = MagicMock()
        self.guard.verify_browser = AsyncMock()
        self.a, self.b = driver("owned-a"), driver("owned-b")
        self.gate = BackgroundGate(self.guard, lambda d: d in (self.a, self.b))
        p = patch("chatgpt_web2api.dom_wait.wait_dom", new=AsyncMock(return_value=True))
        self.wait = p.start()
        self.addCleanup(p.stop)

    async def test_independent_simultaneous_leases(self):
        barrier = asyncio.Barrier(2)
        async def hold(d):
            async with self.gate.scope(d) as lease:
                async with asyncio.timeout(1):
                    await barrier.wait()
                await lease.verify()
                lease.release()
        await asyncio.gather(hold(self.a), hold(self.b))
        self.assertEqual(self.gate.peak_background_leases, 2)
        self.assertEqual(self.gate.background_activations, 2)
        self.assertEqual(self.gate.activations, 0)
        self.assertEqual(self.gate.active, {})
        for d in (self.a, self.b):
            self.assertIsNone(d._foreground_lease)
            self.assertEqual([x.args[0] for x in d._cdp.await_args_list],
                             ["Target.getTargetInfo", "Emulation.setFocusEmulationEnabled"])

    async def test_duplicate_lease_rejected(self):
        async with self.gate.scope(self.a):
            with self.assertRaises(ForegroundUnavailable):
                async with self.gate.scope(self.a):
                    self.fail("duplicate lease")
        self.assertFalse(self.gate.active)

    async def test_changed_socket_rejected(self):
        async with self.gate.scope(self.a) as lease:
            self.a._ws = object()
            with self.assertRaises(ForegroundUnavailable):
                await lease.verify()
        self.assertFalse(self.gate.active)

    async def test_target_mismatch_rejected_before_emulation(self):
        self.a.target_id = "unexpected"
        with self.assertRaises(ForegroundUnavailable):
            async with self.gate.scope(self.a):
                self.fail("wrong target")
        self.assertEqual(self.a._cdp.await_count, 1)
        self.assertFalse(self.gate.active)

    async def test_unowned_target_rejected(self):
        self.a.has_owned_target = False
        with self.assertRaises(ForegroundUnavailable):
            async with self.gate.scope(self.a):
                self.fail("unowned target")
        self.a._cdp.assert_not_awaited()

    async def test_emulation_error_fails_without_fallback(self):
        self.a._cdp.side_effect = [
            {"result": {"targetInfo": {"targetId": "owned-a", "type": "page"}}},
            {"error": {"message": "fixture rejected command"}},
        ]
        with self.assertRaises(ForegroundUnavailable):
            async with self.gate.scope(self.a):
                self.fail("failed command")
        self.assertEqual(self.a._cdp.await_count, 2)
        self.assertFalse(self.gate.active)

    async def test_unconfirmed_focus_fails_closed(self):
        self.wait.return_value = False
        with self.assertRaises(ForegroundUnavailable):
            async with self.gate.scope(self.a):
                self.fail("unverified focus")
        self.guard.verify_browser.assert_not_awaited()
        self.assertFalse(self.gate.active)

    async def test_guard_failure_releases_lease(self):
        self.guard.verify_browser.side_effect = RuntimeError("guard")
        with self.assertRaisesRegex(RuntimeError, "guard"):
            async with self.gate.scope(self.a):
                self.fail("failed guard")
        self.assertFalse(self.gate.active)

    async def test_adopted_target_or_duplicate_owner_excluded(self):
        browser = MagicMock()
        browser.outer._driver.target_id = "login"
        browser.tabs = {0: (self.a, None), 1: (self.b, None)}
        self.assertTrue(OwnedDriverBrowser.owns_worker_target(browser, self.a))
        self.b.target_id = self.a.target_id
        self.assertFalse(OwnedDriverBrowser.owns_worker_target(browser, self.a))
        self.a.target_id = "login"
        self.assertFalse(OwnedDriverBrowser.owns_worker_target(browser, self.a))

    async def test_cold_navigation_activates_owned_target_and_releases_lock(self):
        self.a._js_strict=AsyncMock(return_value="https://chatgpt.com/")
        self.a._is_url_at_conversation=MagicMock(return_value=False)
        old=self.a._cdp.side_effect
        async def command(method,params,**kwargs):
            if method=="Page.bringToFront":
                self.assertTrue(self.gate.navigation_lock.locked())
                return {"result":{}}
            return await old(method,params,**kwargs)
        self.a._cdp.side_effect=command
        async with self.gate.scope(self.a):
            async with self.gate.navigation_scope(self.a,"fixture"):
                self.assertTrue(self.gate.navigation_lock.locked())
                self.assertEqual(self.a._cdp.await_args.args[0],"Page.bringToFront")
            self.assertFalse(self.gate.navigation_lock.locked())
        self.assertFalse(self.gate.active)

    async def test_warm_navigation_never_switches_physical_foreground(self):
        self.a._js_strict=AsyncMock(return_value="https://chatgpt.com/c/fixture")
        self.a._is_url_at_conversation=MagicMock(return_value=True)
        async with self.gate.scope(self.a):
            async with self.gate.navigation_scope(self.a,"fixture"):
                self.assertFalse(self.gate.navigation_lock.locked())
        self.assertEqual([x.args[0] for x in self.a._cdp.await_args_list],
                         ["Target.getTargetInfo","Emulation.setFocusEmulationEnabled"])

    async def test_cold_navigation_target_changed_rejected(self):
        self.a._js_strict=AsyncMock(return_value="https://chatgpt.com/")
        self.a._is_url_at_conversation=MagicMock(return_value=False)
        async with self.gate.scope(self.a):
            self.a._ws=object()
            with self.assertRaises(ForegroundUnavailable):
                async with self.gate.navigation_scope(self.a,"fixture"):
                    self.fail("unverified target")
        self.assertFalse(self.gate.navigation_lock.locked())
