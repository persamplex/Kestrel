import asyncio
import time
import unittest
from collections import Counter
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from chatgpt_web2api.cdp_driver import CDPDriver, SendReadinessError
from chatgpt_web2api.cdp_transport import CDPTransport
from chatgpt_web2api.dom_function_submit import activate_if_supported
from chatgpt_web2api.draft_recovery import recover_plain_draft, inspect_fresh_or_draft
from chatgpt_web2api.kestrel import active_trace, mark_label
from chatgpt_web2api.model_modes import ForegroundUnavailable, ModeUnavailable
from chatgpt_web2api.rest_owned_pool import OwnedDriverBrowser, BackgroundGate


class Update12Tests(unittest.IsolatedAsyncioTestCase):
    def trace(self):
        trace={"marks":{"received":time.monotonic()},"methods":Counter(),"cdp_calls":0}
        token=active_trace.set(trace)
        self.addCleanup(active_trace.reset,token)
        return trace

    async def test_fresh_view_fast_path(self):
        d=MagicMock()
        d._foreground_lease=None
        d._current_conv_id="old"
        with patch("chatgpt_web2api.draft_recovery.enabled",return_value=True), \
             patch("chatgpt_web2api.draft_recovery.inspect_fresh_or_draft",AsyncMock(return_value={"blank":True,"draft":None})), \
             patch("chatgpt_web2api.draft_recovery.recover_plain_draft",AsyncMock()) as recover, \
             patch("chatgpt_web2api.spa_navigation.navigate_fresh",AsyncMock()) as navigate, \
             patch.dict("os.environ",{"W2A_SPA_NAVIGATION":"1"}):
            await CDPDriver.navigate_new_chat(d)
        recover.assert_not_awaited()
        navigate.assert_not_awaited()
        self.assertIsNone(d._current_conv_id)

    async def test_combined_snapshot_is_reused_for_recovery(self):
        d=MagicMock()
        d._foreground_lease=None
        snap={"text":"fixture draft","document":123}
        with patch("chatgpt_web2api.draft_recovery.enabled",return_value=True), \
             patch("chatgpt_web2api.draft_recovery.inspect_fresh_or_draft",AsyncMock(return_value={"blank":False,"draft":snap})), \
             patch("chatgpt_web2api.draft_recovery.recover_plain_draft",AsyncMock(return_value=True)) as recover, \
             patch.dict("os.environ",{"W2A_SPA_NAVIGATION":"1"}):
            await CDPDriver.navigate_new_chat(d)
        recover.assert_awaited_once_with(d,False,snapshot=snap,identity_check=None)

    async def test_blank_probe_guards(self):
        d=MagicMock()
        d._js_strict=AsyncMock(return_value={"blank":True,"draft":None})
        self.assertTrue((await inspect_fresh_or_draft(d,False))["blank"])
        expr=d._js_strict.await_args.args[0]
        for token in ("chatgpt.com","challenge-form","attachment","input[type=file]","[inert]","stop-button"):
            self.assertIn(token,expr)

    async def test_identity_change_prevents_draft_deletion(self):
        d=MagicMock()
        d._js_strict=AsyncMock(return_value=True)
        d._cdp=AsyncMock()
        check=MagicMock(side_effect=[None,ForegroundUnavailable("drift")])
        with patch("chatgpt_web2api.draft_recovery.enabled",return_value=True), \
             patch("chatgpt_web2api.draft_recovery.archive") as saved:
            with self.assertRaises(ForegroundUnavailable):
                await recover_plain_draft(d,False,snapshot={"text":"draft","document":123},identity_check=check)
        saved.assert_called_once()
        d._cdp.assert_not_called()

    def warm_fixture(self):
        d=MagicMock()
        guard=MagicMock()
        guard.verify_browser=AsyncMock()
        gate=MagicMock(spec=BackgroundGate)
        lease=MagicMock()
        lease.assert_identity=MagicMock()
        lease.verify=AsyncMock()
        gate.scope.return_value.__aenter__.return_value=lease
        b=SimpleNamespace(tabs={0:(d,None)},guard=guard,foreground=gate,
                          warm_draft_recoveries=0,warm_blank_verified=0)
        return b,d,lease

    async def test_default_pool_prepare_never_sends_prompt_or_selects_model(self):
        b,d,lease=self.warm_fixture()
        worker=SimpleNamespace(_bridge_collect=AsyncMock(),_init_warm_conv="old")
        b.tabs[0]=(d,worker)
        b._warm_blank=AsyncMock()
        b.warm_helpers_expression=OwnedDriverBrowser.warm_helpers_expression
        b.owns_worker_target=MagicMock(return_value=True)
        d._js_strict=AsyncMock(return_value=True)
        with patch.dict("os.environ",{"KESTREL_WARMUP_SEND_PROMPT":"0","KESTREL_WARMUP_PROMPT_FILE":"/nonexistent/fixture"}),patch("chatgpt_web2api.lock_resolver.resolve_mutation_lock",return_value=(9222,"fixture")),patch("chatgpt_web2api.lock_resolver.MutationLock",return_value=MagicMock()),patch("chatgpt_web2api.model_modes.UI") as ui:
            await OwnedDriverBrowser.prepare(b,0)
        worker._bridge_collect.assert_not_awaited()
        ui.assert_not_called()
        b._warm_blank.assert_awaited_once_with(d,lease,allow_navigation=False,wait_seconds=15)
        b.foreground.scope.assert_called_once_with(d,preparation=True)
        self.assertIsNone(worker._init_warm_conv)
        with patch("chatgpt_web2api.draft_recovery.inspect_fresh_or_draft",AsyncMock(return_value={"blank":True,"draft":None})):
            await OwnedDriverBrowser.check_spare(b,0)
        with patch("chatgpt_web2api.draft_recovery.inspect_fresh_or_draft",AsyncMock(return_value={"blank":False,"draft":{"text":"fixture"}})):
            with self.assertRaises(RuntimeError):
                await OwnedDriverBrowser.check_spare(b,0)
        worker._bridge_collect.assert_not_awaited()

    async def test_cold_blank_waits_for_full_form_hydration(self):
        b,d,lease=self.warm_fixture()
        blank={"blank":True,"draft":None}
        with patch("chatgpt_web2api.draft_recovery.inspect_fresh_or_draft",AsyncMock(side_effect=[{"blank":False,"draft":None},blank,blank])),patch("chatgpt_web2api.draft_recovery.recover_plain_draft",AsyncMock()) as recover:
            await OwnedDriverBrowser._warm_blank(b,d,lease,allow_navigation=False,wait_seconds=2)
        b.guard.check.assert_called()
        recover.assert_not_awaited()
        self.assertEqual(b.warm_blank_verified,1)

    async def test_warm_blank_requires_verified_state(self):
        b,d,lease=self.warm_fixture()
        b.guard.prepare_browser=AsyncMock()
        with patch("chatgpt_web2api.draft_recovery.inspect_fresh_or_draft",AsyncMock(return_value={"blank":True,"draft":None})), patch("chatgpt_web2api.draft_recovery.recover_plain_draft",AsyncMock()) as recover:
            await OwnedDriverBrowser._warm_blank(b,d,lease,allow_navigation=False)
        recover.assert_not_awaited()
        self.assertEqual(b.warm_blank_verified,1)

    async def test_warm_draft_archived_before_ready(self):
        b,d,lease=self.warm_fixture()
        b.guard.prepare_browser=AsyncMock()
        draft={"text":"fixture draft","document":123}
        with patch("chatgpt_web2api.draft_recovery.inspect_fresh_or_draft",AsyncMock(side_effect=[{"blank":False,"draft":draft},{"blank":True,"draft":None}])), patch("chatgpt_web2api.draft_recovery.recover_plain_draft",AsyncMock(return_value=True)) as recover:
            await OwnedDriverBrowser._warm_blank(b,d,lease,allow_navigation=False)
        recover.assert_awaited_once_with(d,False,snapshot=draft,identity_check=lease.assert_identity)
        b.guard.prepare_browser.assert_awaited_once()
        self.assertEqual(b.warm_blank_verified,1)

    async def test_unknown_warm_content_never_ready(self):
        b,d,lease=self.warm_fixture()
        with patch("chatgpt_web2api.draft_recovery.inspect_fresh_or_draft",AsyncMock(return_value={"blank":False,"draft":None})), patch("chatgpt_web2api.draft_recovery.recover_plain_draft",AsyncMock()) as recover:
            with self.assertRaises(ModeUnavailable):
                await OwnedDriverBrowser._warm_blank(b,d,lease,allow_navigation=False)
        recover.assert_not_awaited()
        self.assertEqual(b.warm_blank_verified,0)

    async def test_warm_readiness_failure_is_typed(self):
        from chatgpt_web2api.dynamic_pool import TransientPrepareFailure
        b,d,lease=self.warm_fixture()
        b.owns_worker_target=MagicMock(return_value=True)
        b.guard.verify_browser.side_effect=ModeUnavailable("fixture")
        with self.assertRaises(TransientPrepareFailure):
            await OwnedDriverBrowser.prepare(b,0)
        b.foreground.scope.assert_not_called()

    async def test_unknown_warm_identity_fails_closed(self):
        b,d,lease=self.warm_fixture()
        lease.assert_identity.side_effect=ForegroundUnavailable("drift")
        with self.assertRaises(ForegroundUnavailable):
            await OwnedDriverBrowser._warm_blank(b,d,lease,allow_navigation=False)

    async def test_click_profiling_is_single_attempt(self):
        trace=self.trace()
        d=MagicMock()
        now=time.time_ns()/1e6
        d._cdp=AsyncMock(return_value={"result":{"result":{"value":{"status":"activated","timing":{
            "wall_start_ms":now,"wall_end_ms":now+1,"js_ms":1,"check_ms":.1,"click_ms":.8
        }}}}})
        self.assertTrue(await activate_if_supported(d,{}))
        d._cdp.assert_awaited_once()
        self.assertFalse(d._cdp.await_args.kwargs["_retry"])
        self.assertEqual(trace["phase_ms"]["send_dom_click_ms"],.8)
        self.assertIn("send_dom_roundtrip_ms",trace["phase_ms"])

    async def test_uncertain_click_never_replayed(self):
        self.trace()
        for result in ({"error":{"message":"private fixture"}},{"result":{"result":{"value":"unknown"}}}):
            d=MagicMock()
            d._cdp=AsyncMock(return_value=result)
            with self.assertRaises(SendReadinessError):
                await activate_if_supported(d,{})
            d._cdp.assert_awaited_once()
            self.assertFalse(d._cdp.await_args.kwargs["_retry"])

    async def test_protocol_and_js_error_categories_are_sanitized(self):
        trace=self.trace()
        d=MagicMock()
        d._msg_id=0
        d._pending={}
        transport=CDPTransport(d)
        cases=[
            ({"error":{"message":"secret fixture text"}},"protocol_error"),
            ({"result":{"exceptionDetails":{"text":"secret fixture text"}}},"javascript_exception"),
        ]
        for response,kind in cases:
            async def send(payload):
                d._pending[d._msg_id].set_result(response)
            d._ws.send=AsyncMock(side_effect=send)
            await transport._cdp("Runtime.evaluate",{"expression":"secret fixture text"},_retry=False)
            self.assertEqual(trace["cdp_errors"][-1]["kind"],kind)
        self.assertEqual(trace["cdp_error_count"],2)
        self.assertNotIn("secret",str(trace["cdp_errors"]))

    async def test_timeout_classification_and_pending_cleanup(self):
        trace=self.trace()
        d=MagicMock()
        d._msg_id=0
        d._pending={}
        d._ws.send=AsyncMock()
        transport=CDPTransport(d)
        with self.assertRaises(TimeoutError):
            await transport._cdp("Runtime.evaluate",{},timeout=.01,_retry=False)
        self.assertEqual(trace["cdp_errors"][-1]["kind"],"timeout")
        self.assertFalse(d._pending)
        self.assertFalse(transport._timed)

    async def test_diagnostic_labels_are_allowlisted(self):
        trace=self.trace()
        mark_label("ack_source","identity")
        mark_label("ack_source","secret")
        mark_label("unknown","secret")
        self.assertEqual(trace["labels"],{"ack_source":"identity"})
