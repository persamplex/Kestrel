"""Bounded REST worker pool for one signed-in browser profile and one principal."""
from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import json
import logging
import math
import os
import time
import weakref
from contextlib import asynccontextmanager

from aiohttp import web

from .async_dispatch import Busy, Dispatcher, QueueTimeout, resources
from .breakers import BreakerKind
from .cdp_driver import CloudflareChallengeError, AuthExpiredError, CDPDriver, CDPJSError, RateLimitError, is_rate_limited_text
from .dynamic_pool import DynamicPool, CleanCreateFailure, TransientPrepareFailure, RecycleDeferred, RecycleQuarantined
from .kestrel import active_trace, mark
from .model_modes import ID_RE, ModeUnavailable, ForegroundUnavailable
from .selectors import selectors, visible_editor
from .pool_scaling import cpu_budget, memory_budget, plan
from .rest_driver_queue import RestDriverQueue

logger = logging.getLogger(__name__)


async def wait_completed_ui(driver, *, target, socket, cid, route, document,
                            predicate, guard, purpose, timeout=10):
    """Read-only bounded settling after a verified completed model turn.

    Never navigate, modify a draft, click, or retry a transport operation.
    Pin the same owned page, socket, route and document for every probe.
    """
    from .kestrel import audit_event
    started=time.monotonic()
    probes=0
    reason="composer_not_idle"
    def identity():
        return (driver.has_owned_target and driver.is_connected
                and driver.target_id==target and driver._ws is socket
                and driver._current_conv_id==cid)
    async def verify():
        if not identity():return False
        href=await driver._js_strict("location.href",timeout=3)
        doc=await driver._js_strict("performance.timeOrigin",timeout=3)
        return identity() and href==route and doc==document
    try:
        async with asyncio.timeout(timeout):
            while True:
                guard.check()
                if not await verify():
                    reason="identity_changed"
                    break
                probes+=1
                ready=await driver._js_strict(predicate,timeout=3)
                if ready is True:
                    if not await verify():
                        reason="identity_changed"
                        break
                    guard.check()
                    reason="ready"
                    break
                if probes==1:
                    audit_event("completed_ui_settling",purpose=purpose)
                await asyncio.sleep(.2)
    except TimeoutError:
        # A local polling deadline may expire between CDP calls. In every
        # case we have no current readiness proof, so fail closed.
        pass
    finally:
        audit_event("completed_ui_settle",purpose=purpose,outcome=reason,
                    probes=probes,elapsed_ms=round((time.monotonic()-started)*1000,3))
    return reason


class AccountGuard:
    def __init__(self, breakers):
        self.breakers = breakers
        self.cooldown_until = 0.0
        self.auth_blocked = False
        self.auth_reason = "auth_required"

    def remaining(self):
        return max(0, math.ceil(self.cooldown_until - time.monotonic()))

    def note_rate_limit(self, seconds):
        self.cooldown_until = max(self.cooldown_until, time.monotonic() + max(1, int(seconds)))

    def block_auth(self, reason="auth_required"):
        self.auth_blocked = True
        if reason == "cloudflare_challenge" or self.auth_reason != "cloudflare_challenge":
            self.auth_reason = reason
        self.breakers.trip(BreakerKind.AUTH_EXPIRED, "Browser authentication or verification required")

    def check(self):
        if self.auth_blocked or self.breakers.is_open(BreakerKind.AUTH_EXPIRED):
            if self.auth_reason == "cloudflare_challenge":
                raise CloudflareChallengeError()
            raise AuthExpiredError("Current browser requires manual authentication")
        if (remaining := self.remaining()) > 0:
            exc = RateLimitError(retry_after=remaining)
            exc.local_cooldown = True
            raise exc

    @staticmethod
    def readiness_expression():
        composer = selectors()["composer"]
        editor = visible_editor(json.dumps('div.ProseMirror[contenteditable="true"][role="textbox"][data-composer-markdown], ' + composer["editor"] + ", " + composer["fallback"]))
        return (
            "(()=>{const e=(" + editor + ")||[...document.querySelectorAll('input[placeholder=\"Ask ChatGPT\"],textarea[placeholder=\"Ask ChatGPT\"]')].find(x=>{const r=x.getBoundingClientRect();return r.width>0&&r.height>0&&getComputedStyle(x).visibility==='visible'&&!x.matches(':disabled,[readonly],[aria-disabled=true]')&&typeof window.sendMessage==='function'});"
            "return {origin:location.origin==='https://chatgpt.com',"
            "signed_in:!!e,"
            "composer:!!e&&(e.isContentEditable||e.tagName==='TEXTAREA'||(e.tagName==='INPUT'&&e.placeholder==='Ask ChatGPT'&&typeof window.sendMessage==='function'))"
            "&&!e.matches(':disabled,[aria-disabled=true],[readonly]'),"
            "challenge:!!document.querySelector('#challenge-form,#cf-challenge-running,[id^=cf-chl-],iframe[src*=\"challenges.cloudflare.com\"]')||/just a moment|attention required|checking your browser/i.test(document.title),"
            "login:[...document.querySelectorAll('a[href*=\"/auth/login\"],button[data-testid=login-button]')].some(x=>x.getClientRects().length&&getComputedStyle(x).visibility==='visible'),"
            "notice:[...document.querySelectorAll('[role=alert],[role=dialog]')].filter(e=>e.getClientRects().length).map(e=>e.innerText).join(' ').slice(0,2000)}})()"
        )

    async def observe_browser(self, driver, *, require_focus=False):
        self.check()
        expression = self.readiness_expression()
        if require_focus:
            expression = ("(()=>{const flags=" + expression +
                          ";return {...flags,focused:(" + ForegroundGate.FOCUSED + ")}})()")
        flags = await driver._js_strict(expression, timeout=4 if not require_focus else 3)
        if not isinstance(flags, dict):
            return False
        if flags.get("challenge") is True:
            self.block_auth("cloudflare_challenge")
            raise CloudflareChallengeError()
        if flags.get("login") is True:
            self.block_auth()
            raise AuthExpiredError("Current browser requires manual authentication")
        notice = flags.get("notice", "")
        if isinstance(notice, str) and is_rate_limited_text(notice):
            exc = RateLimitError.from_text(notice)
            self.note_rate_limit(exc.retry_after)
            raise exc
        self.check()
        ready = all(flags.get(k) is True for k in ("origin", "signed_in", "composer")) and flags.get("challenge") is False and flags.get("login") is False
        if ready and require_focus and flags.get("focused") is not True:
            raise ForegroundUnavailable("Owned tab lost foreground focus before Send")
        return ready

    async def prepare_browser(self, driver, timeout=50, poll=.15):
        # Do not navigate while the ordinary home shell is hydrating.
        started = time.monotonic()
        deadline = started + timeout
        while (remaining := deadline - time.monotonic()) > 0:
            try:
                async with asyncio.timeout(remaining):
                    if await self.observe_browser(driver):
                        logger.info("Owned UI ready after %.3fs target=%s", time.monotonic() - started,driver.target_id)
                        return
            except (CDPJSError, TimeoutError):
                pass
            await asyncio.sleep(min(poll, max(0, deadline - time.monotonic())))
        raise ModeUnavailable("Visible editable composer did not become ready")

    async def verify_browser(self, driver, *, require_focus=False):
        if not await self.observe_browser(driver, require_focus=require_focus):
            raise ModeUnavailable("Visible editable composer is not ready")


class ForegroundLease:
    """One foreground UI transaction, not a generation lease."""
    def __init__(self, gate, driver):
        self.gate, self.driver, self.target = gate, driver, driver.target_id
        self.released = False

    async def verify(self):
        if self.released or not self.driver.has_owned_target or self.driver.target_id != self.target:
            raise ForegroundUnavailable("Owned foreground target changed before Send")
        await self.gate.guard.verify_browser(self.driver, require_focus=True)
        if self.released or not self.driver.has_owned_target or self.driver.target_id != self.target:
            raise ForegroundUnavailable("Owned foreground target changed before Send")

    def release(self):
        if self.released:
            return
        self.released = True
        mark("foreground_released")
        self.gate.lock.release()


class ForegroundGate:
    mode = "foreground"
    # Browser input focus is shared even though page targets are independent.
    # Do not fake visibility/focus or alter browser security settings.
    FOCUSED = "document.visibilityState==='visible'&&document.hasFocus()"

    def __init__(self, guard):
        self.guard = guard
        self.lock = asyncio.Lock()
        self.activations = 0
        self.focus_reuses = 0
        self.failures = 0

    @asynccontextmanager
    async def scope(self, driver):
        from .dom_wait import wait_dom
        mark("foreground_wait_start")
        try:
            async with asyncio.timeout(20):
                await self.lock.acquire()
        except TimeoutError as exc:
            self.failures += 1
            raise ForegroundUnavailable("Foreground UI busy; message not submitted") from exc
        mark("foreground_wait_end")
        lease = ForegroundLease(self, driver)
        try:
            try:
                self.guard.check()
                if not driver.has_owned_target or not driver.target_id:
                    raise ForegroundUnavailable("Owned foreground target required")
                # Reuse the actual foreground only after a fresh observation.
                # This is not a cached focus assumption or an emulation override.
                mark("foreground_probe_start")
                focused = await driver._js_strict(self.FOCUSED, timeout=3)
                mark("foreground_probe_end")
                mark("foreground_switch_start")
                if focused is not True:
                    reply = await driver._cdp("Page.bringToFront", {}, timeout=3, _retry=False)
                    if "error" in reply:
                        raise ForegroundUnavailable("Browser rejected tab activation")
                mark("foreground_switch_end")
                mark("foreground_focus_start")
                if focused is not True:
                    if not await wait_dom(driver, "()=>"+self.FOCUSED, timeout=3):
                        raise ForegroundUnavailable("Owned tab could not gain foreground focus")
                mark("foreground_focus_end")
                mark("foreground_verify_start")
                await lease.verify()
                mark("foreground_verify_end")
                self.activations += 1
                if focused is True:
                    self.focus_reuses += 1
                driver._foreground_lease = lease
                mark("foreground_ready")
            except Exception:
                self.failures += 1
                raise
            yield lease
        finally:
            # Release on cancellation, validation failure or an uncertain click.
            # The driver may already have released after its one Send click.
            if getattr(driver, "_foreground_lease", None) is lease:
                driver._foreground_lease = None
            lease.release()


    @asynccontextmanager
    async def navigation_scope(self, driver, conversation_id):
        # The physical foreground lock is already held by scope().
        lease = driver._foreground_lease
        if not isinstance(lease, ForegroundLease) or lease.gate is not self:
            raise ForegroundUnavailable("Navigation requires the owned UI lease")
        await lease.verify()
        yield
        await lease.verify()


class BackgroundLease:
    """One owned page/CDP session. Never borrow or replay another target."""
    def __init__(self, gate, driver):
        self.gate, self.driver = gate, driver
        self.target, self.socket = driver.target_id, driver._ws
        self.released = False

    def assert_identity(self):
        if (self.released or not self.driver.has_owned_target
                or self.driver.target_id != self.target
                or self.driver._ws is not self.socket
                or self.gate.active.get(self.target) is not self
                or not self.gate.owns(self.driver)):
            raise ForegroundUnavailable("Owned background target or CDP session changed; stopped before Send")

    async def verify(self):
        self.assert_identity()
        # This checks authentication, rate limit, challenge, origin, editor
        # and the page-reported focus state. Under explicit CDP focus emulation
        # the latter is NOT evidence of physical foreground ownership.
        await self.gate.guard.verify_browser(self.driver, require_focus=True)
        self.assert_identity()

    def release(self):
        if self.released:
            return
        self.released = True
        if self.gate.active.get(self.target) is self:
            del self.gate.active[self.target]
        mark("foreground_released")


class BackgroundGate:
    """Explicit, target-scoped browser focus emulation for owned REST workers.

    The caller still holds its own MutationLock. Never emulate on the
    adopted sign-in page, alter JS APIs or fall back to a foreground click.
    A transport change or an uncertain activation fails closed.
    """
    mode = "background"
    def __init__(self, guard, owns):
        self.guard, self.owns = guard, owns
        self.active = {}
        self.activations = 0  # physical foreground activations
        self.focus_reuses = 0
        self.failures = 0
        self.background_activations = 0
        self.peak_background_leases = 0
        self.background_focus_reuses = 0
        self.background_focus_setups = 0
        self.warm_focus_preparations = 0
        self._focus_sessions = weakref.WeakKeyDictionary()
        # Cold navigation can require actual foreground rendering even when
        # input focus is emulated. Serialize only those physical activations.
        self.navigation_lock = asyncio.Lock()

    @property
    def request_leases(self):
        return sum(not lease.preparation for lease in self.active.values())

    @asynccontextmanager
    async def scope(self, driver, *, preparation=False):
        from .dom_wait import wait_dom
        mark("foreground_wait_start")
        self.guard.check()
        target = driver.target_id
        if not target or not driver.has_owned_target or not self.owns(driver):
            self.failures += 1
            raise ForegroundUnavailable("Owned background target required")
        if target in self.active:
            self.failures += 1
            raise ForegroundUnavailable("Background target already leased")
        lease = BackgroundLease(self, driver)
        lease.preparation = preparation
        self.active[target] = lease
        self.peak_background_leases = max(self.peak_background_leases, self.request_leases)
        mark("foreground_wait_end")
        try:
            try:
                # The command is scoped to the page websocket. Ask that very
                # session for its identity rather than trusting a cached URL.
                mark("foreground_probe_start")
                info = await driver._cdp("Target.getTargetInfo", {}, timeout=3, _retry=False)
                observed = info.get("result", {}).get("targetInfo", {})
                if "error" in info or observed.get("targetId") != target or observed.get("type") != "page":
                    raise ForegroundUnavailable("Background target identity not verified")
                lease.assert_identity()
                mark("foreground_probe_end")
                mark("foreground_focus_start")
                cached = self._focus_sessions.get(driver)
                reused = False
                # A session-local hint is never proof of focus or authorization.
                # Every lease still checks real target identity and live guard.
                if cached is not None and cached[0] == target and cached[1] is lease.socket:
                    try:
                        mark("foreground_verify_start")
                        await lease.verify()
                        mark("foreground_verify_end")
                        reused = True
                    except ForegroundUnavailable:
                        # Re-establish focus only before a send and only while
                        # the original owned socket is still confirmed.
                        lease.assert_identity()
                if not reused:
                    self._focus_sessions.pop(driver, None)
                    reply = await driver._cdp("Emulation.setFocusEmulationEnabled",
                                              {"enabled": True}, timeout=3, _retry=False)
                    if "error" in reply or "result" not in reply:
                        raise ForegroundUnavailable("Browser rejected target focus emulation")
                    lease.assert_identity()
                    if not await wait_dom(driver, "()=>"+ForegroundGate.FOCUSED, timeout=3):
                        raise ForegroundUnavailable("Emulated page focus did not verify")
                    mark("foreground_focus_end")
                    mark("foreground_verify_start")
                    await lease.verify()
                    mark("foreground_verify_end")
                    self._focus_sessions[driver] = (target, lease.socket)
                    self.background_focus_setups += 1
                else:
                    mark("foreground_focus_end")
                if preparation:
                    self.warm_focus_preparations += 1
                else:
                    self.background_activations += 1
                    if reused:
                        self.background_focus_reuses += 1
                driver._foreground_lease = lease
                mark("foreground_ready")
            except Exception:
                self._focus_sessions.pop(driver, None)
                self.failures += 1
                raise
            yield lease
        finally:
            if getattr(driver, "_foreground_lease", None) is lease:
                driver._foreground_lease = None
            lease.release()
            # Emulation remains confined to this owned session while its
            # generation is being observed. Chrome resets it on session
            # disconnect; the next request must independently verify it.




    @asynccontextmanager
    async def navigation_scope(self, driver, conversation_id):
        from .kestrel import audit_event
        from .dom_wait import wait_dom
        lease = driver._foreground_lease
        if not isinstance(lease, BackgroundLease) or lease.gate is not self:
            raise ForegroundUnavailable("Navigation requires the owned UI lease")
        lease.assert_identity()
        self.guard.check()
        url = await driver._js_strict("location.href",timeout=3)
        lease.assert_identity()
        if driver._is_url_at_conversation(url,conversation_id):
            audit_event("navigation_guard_activation",mode="background_reuse",physical=False)
            yield
            await lease.verify()
            return
        async with self.navigation_lock:
            lease.assert_identity()
            self.guard.check()
            info = await driver._cdp("Target.getTargetInfo",{},timeout=3,_retry=False)
            target_info=info.get("result",{}).get("targetInfo",{})
            if ("error" in info or target_info.get("targetId")!=lease.target
                    or target_info.get("type")!="page"):
                raise ForegroundUnavailable("Navigation target identity not verified")
            lease.assert_identity()
            reply=await driver._cdp("Page.bringToFront",{},timeout=3,_retry=False)
            if "error" in reply or "result" not in reply:
                raise ForegroundUnavailable("Navigation foreground activation failed")
            if not await wait_dom(driver,"()=>"+ForegroundGate.FOCUSED,timeout=3):
                raise ForegroundUnavailable("Navigation foreground readiness failed")
            await lease.verify()
            audit_event("navigation_guard_activation",mode="cold_navigation",physical=True)
            yield
            await lease.verify()


class OwnedDriverBrowser:
    """Own only the newly created tabs; the adopted sign-in tab is never leased."""
    def __init__(self, outer, guard):
        self.outer = outer
        self.guard = guard
        self.tabs = {}
        self.warm_draft_recoveries = 0
        self.warm_blank_verified = 0
        self.warm_recycled = 0
        self.recycle_full_navigation = 0
        self.recycle_recovered = 0
        self.last_recycle_probe = None
        self.last_prepare_probe = None
        mode = os.getenv("KESTREL_UI_EXECUTION_MODE", "background")
        if mode not in {"foreground", "background"}:
            raise ValueError("Invalid KESTREL_UI_EXECUTION_MODE")
        self.foreground = (BackgroundGate(guard, self.owns_worker_target)
                           if mode == "background" else ForegroundGate(guard))
        self.config = dataclasses.replace(
            outer._config,
            chatgpt=dataclasses.replace(outer._config.chatgpt, tab_mode="owned", parallel_tabs=True),
        )

    def owns_worker_target(self, driver):
        target = driver.target_id
        return bool(target and driver.has_owned_target
                    and target != self.outer._driver.target_id
                    and sum(d is driver and d.target_id == target for d, _ in self.tabs.values()) == 1
                    and sum(d.target_id == target for d, _ in self.tabs.values()) == 1)

    async def create(self, slot):
        from .api_server import APIServer

        create_started=time.monotonic()
        driver = CDPDriver(
            cdp_port=self.config.chrome.cdp_port, tab_mode="owned",
            instance_id=f"kestrel-rest-worker-{self.config.chrome.cdp_port}-{slot}",
            breakers=self.outer._breakers, parallel_tabs=True,
            register_owned=False, owned_model_home=True, owned_ui_prepare=self.guard.prepare_browser,
            submission_guard=self.guard.verify_browser,
            owned_background=True,
        )
        self.tabs[slot] = (driver, None)
        try:
            await driver.connect()
            if (not driver.has_owned_target or driver.target_id == self.outer._driver.target_id
                    or any(d.target_id == driver.target_id for s, (d, _) in self.tabs.items() if s != slot)):
                raise RuntimeError("Owned target identity is not unique")
            worker = APIServer(
                self.config, driver, breakers=self.outer._breakers,
                internal_worker=True, rate_guard=self.guard,
                failed_requests=self.outer._failed_requests,
                foreground_gate=self.foreground,
            )
            self.tabs[slot] = (driver, worker)
            logger.info("WARMUP_TARGET worker=%s target=%s create_ms=%.3f",slot,driver.target_id,(time.monotonic()-create_started)*1000)
        except BaseException as exc:
            known_owned = self.owns_worker_target(driver)
            if driver.target_id and not known_owned:
                # Do not close a target whose ownership is ambiguous.
                raise
            try:
                await self.drop(slot)
            except Exception:
                logger.error("Owned driver creation cleanup could not be verified")
                raise
            if known_owned and isinstance(exc, (ModeUnavailable,AuthExpiredError,RateLimitError)):
                if isinstance(exc,AuthExpiredError):
                    self.guard.block_auth(getattr(exc,"code","auth_required"))
                if isinstance(exc,RateLimitError) and not getattr(exc,"local_cooldown",False):
                    self.guard.note_rate_limit(exc.retry_after)
                raise CleanCreateFailure("Owned readiness failed; target removal verified") from exc
            raise

    async def prepare(self, slot):
        from pathlib import Path
        from urllib.parse import urlsplit
        from .lock_resolver import MutationLock, resolve_mutation_lock
        driver, worker = self.tabs[slot]
        logger.info("WARMUP_STARTED worker=%s target=%s", slot,driver.target_id)
        warm_started=time.monotonic()
        stamps={"prepare_start":warm_started}
        def step(name):
            stamps[name]=time.monotonic()
        outcome="failed"
        send_prompt=os.getenv("KESTREL_WARMUP_SEND_PROMPT","0")=="1"
        try:
            if not send_prompt:
                # Prepare only the ordinary owned fresh page. The actual
                # request carries its own complete protocol instruction and
                # selects its requested effort; no synthetic turn is needed.
                worker._init_warm_conv=None
                async with MutationLock(*resolve_mutation_lock(driver, True)):
                    step("mutation_lock_acquired")
                    async with self.foreground.scope(driver,preparation=True) as lease:
                        step("foreground_acquired")
                        # The early sign-in shell may expose a provisional
                        # editor before the actual model picker/form hydrate.
                        # Wait for the full blank/draft contract, not just
                        # the initial account readiness probe.
                        await self._warm_blank(driver,lease,allow_navigation=False,wait_seconds=15)
                        step("blank_verified")
                        if await driver._js_strict(self.warm_helpers_expression(),timeout=3) is not True:
                            raise ModeUnavailable("Warm tab helpers unavailable")
                        lease.assert_identity()
                        step("helpers_verified")
                outcome="ready"
                logger.info("WARMUP_READY worker=%s mode=blank submitted=false elapsed_ms=%.3f",
                            slot,(time.monotonic()-warm_started)*1000)
                return
            prompt = Path(os.getenv("KESTREL_WARMUP_PROMPT_FILE", "/data/config/warmup_prompt.txt")).read_text().strip()
            if not prompt:
                raise ValueError("Empty warmup prompt")
            step("prompt_loaded")
            async with MutationLock(*resolve_mutation_lock(driver, True)):
                step("mutation_lock_acquired")
                async with self.foreground.scope(driver) as lease:
                    step("foreground_acquired")
                    await lease.verify()
                    step("foreground_verified")
                    phase=time.monotonic()
                    raw = await worker._bridge_collect(prompt, "gpt-6.2", 90, literal=False)
                    step("send_and_sse_done")
                    logger.info("WARMUP_PHASE worker=%s stage=send_and_sse elapsed_ms=%.3f",slot,(time.monotonic()-phase)*1000)
                from .json_bridge import reply_object, reply_shape
                logger.info("WARMUP_REPLY worker=%s shape=%s chars=%s",slot,reply_shape(raw),len(raw))
                if reply_object(raw) != {"content":"READY","tool_calls":[]}:
                    raise ValueError("Warmup response mismatch")
                step("reply_validated")
                phase=time.monotonic()
                cid = urlsplit(await driver._js_strict("location.href",timeout=4)).path.rstrip("/").split("/")[-1]
                if not ID_RE.fullmatch(cid) or not driver._is_url_at_conversation(await driver._js_strict("location.href"),cid):
                    raise ValueError("Warmup conversation not confirmed")
                driver._current_conv_id = cid
                step("conversation_verified")
                logger.info("WARMUP_PHASE worker=%s stage=conversation_verified elapsed_ms=%.3f",slot,(time.monotonic()-phase)*1000)
                phase=time.monotonic()
                from .model_modes import UI, resolve_mode
                _, _, effort = resolve_mode(os.getenv("KESTREL_WARMUP_MODEL", "GPT-6.2-instant"))
                async with self.foreground.scope(driver) as model_lease:
                    step("model_foreground_acquired")
                    await model_lease.verify()
                    step("model_foreground_verified")
                    async with asyncio.timeout(15):
                        await UI(driver).set_effort(effort)
                logger.info("WARMUP_MODEL_READY worker=%s effort=%s elapsed_ms=%.3f",slot,effort,(time.monotonic()-phase)*1000)
                step("model_ready")
                worker._init_warm_conv = cid
                outcome="ready"
                logger.info("WARMUP_READY worker=%s conversation_id=%s elapsed_ms=%.3f",slot,cid,(time.monotonic()-warm_started)*1000)
        except Exception as exc:
            if isinstance(exc,AuthExpiredError): self.guard.block_auth(getattr(exc,"code","auth_required"))
            if isinstance(exc,RateLimitError) and not getattr(exc,"local_cooldown",False):
                self.guard.note_rate_limit(exc.retry_after)
            logger.warning("WARMUP_FAILED worker=%s type=%s reason=%s network_request_id=%s",slot,type(exc).__name__,getattr(exc,"reason","unavailable"),getattr(exc,"network_request_id",None))
            raise TransientPrepareFailure("Warmup not verified") from exc
        finally:
            if os.getenv("KESTREL_SEND_TRACE","1")=="1":
                phases={k:round((v-warm_started)*1000,3) for k,v in stamps.items()}
                logger.info("WARMUP_TRACE worker=%s target=%s outcome=%s elapsed_ms=%.3f phases=%s",
                    slot,driver.target_id,outcome,(time.monotonic()-warm_started)*1000,
                    json.dumps(phases,separators=(",",":")))

    async def idle_safe(self, slot):
        driver, _ = self.tabs[slot]
        if not self.owns_worker_target(driver) or not driver.is_connected:
            return False
        return await driver._js_strict("""!document.querySelector('button[data-testid="stop-button"],button[aria-label*="Stop generating" i]')""",timeout=3) is True

    @staticmethod
    def recycle_safe_expression():
        editor=visible_editor(json.dumps(selectors()["composer"]["editor"]+", "+selectors()["composer"]["fallback"]))
        return ("(()=>{const e="+editor+";return ("+RestOwnedPool.safe_preload_expression()+")"
                "&&!!e&&!e.closest('[inert]')&&!e.querySelector('img,video,a,button,[contenteditable=false]');})()")

    async def _warm_blank(self,driver,lease,*,allow_navigation,wait_seconds=0):
        from .draft_recovery import inspect_fresh_or_draft,recover_plain_draft
        lease.assert_identity()
        state=await inspect_fresh_or_draft(driver,False)
        lease.assert_identity()
        deadline=time.monotonic()+wait_seconds
        while not (state and (state.get("blank") or state.get("draft"))) and time.monotonic()<deadline:
            self.guard.check()
            await asyncio.sleep(min(.25,max(0,deadline-time.monotonic())))
            lease.assert_identity()
            remaining=deadline-time.monotonic()
            if remaining<=0:break
            try:
                async with asyncio.timeout(remaining):
                    state=await inspect_fresh_or_draft(driver,False)
            except TimeoutError:
                break
            lease.assert_identity()
        if not (state and (state.get("blank") or state.get("draft"))):
            if not allow_navigation:
                raise ModeUnavailable("Warm composer is neither blank nor recoverable")
            # New chat SPA leaves old turn nodes mounted on this UI build.
            # Do not accept those nodes as a clean conversation or wait 11s
            # before a reload. Start one known public navigation immediately.
            if await driver._js_strict(self.recycle_safe_expression(),timeout=3) is not True:
                raise RecycleQuarantined("Recycle navigation would discard unverified content")
            lease.assert_identity()
            self.recycle_full_navigation+=1
            started=time.monotonic()
            try:
                async with asyncio.timeout(30):
                    await driver.navigate_new_chat(force_full=True,maintenance=True)
            finally:
                logger.info("Recycle full navigation elapsed %.3fs",time.monotonic()-started)
            lease.assert_identity()
            state=await inspect_fresh_or_draft(driver,False)
        if state and state.get("draft"):
            if not await recover_plain_draft(driver,False,snapshot=state["draft"],identity_check=lease.assert_identity):
                raise ModeUnavailable("Warm draft cannot be safely recovered")
            self.warm_draft_recoveries+=1
            await self.guard.prepare_browser(driver,timeout=8,poll=.2)
        await lease.verify()
        state=await inspect_fresh_or_draft(driver,False)
        lease.assert_identity()
        if not state or state.get("blank") is not True:
            raise ModeUnavailable("Warm blank state not verified")
        driver._current_conv_id=None
        self.warm_blank_verified+=1

    async def recycle(self,slot,session):
        from .lock_resolver import MutationLock,resolve_mutation_lock
        driver,worker=self.tabs[slot]
        if not self.owns_worker_target(driver) or not driver.is_connected or worker._recovery.dirty:
            raise RuntimeError("Cannot recycle unverified worker")
        try:
            self.guard.check()
        except (AuthExpiredError,RateLimitError):
            raise RecycleDeferred("Account not available")
        key=resolve_mutation_lock(driver,True)
        async with MutationLock(*key):
            if resolve_mutation_lock(driver,True)!=key:
                raise ForegroundUnavailable("Recycle target changed")
            async with self.foreground.scope(driver,preparation=True) as lease:
                lease.assert_identity()
                if session.startswith("conversation:"):
                    cid=session.split(":",1)[1]
                    if not driver._is_url_at_conversation(await driver._js_strict("location.href",timeout=3),cid):
                        raise RecycleDeferred("Idle conversation route changed")
                if await driver._js_strict(self.recycle_safe_expression(),timeout=3) is not True:
                    raise RecycleDeferred("Idle tab has unsent content or active generation")
                lease.assert_identity()
                try:
                    await self._warm_blank(driver,lease,allow_navigation=True)
                except (AuthExpiredError,RateLimitError):
                    raise RecycleQuarantined("Account changed during reset")
                except Exception as exc:
                    # Navigation may have succeeded but hydration/verification
                    # has not. Keep the target reserved; never delete a live
                    # tab merely for a readiness failure.
                    if not self.owns_worker_target(driver) or not driver.is_connected:
                        raise
                    lease.assert_identity()
                    await self._record_recycle_probe(driver)
                    try:
                        async with asyncio.timeout(5):
                            await self._finish_recovery(driver,lease)
                    except Exception:
                        raise RecycleQuarantined("Same-target readiness not confirmed") from exc
                self._reset_worker_state(worker)
                self.warm_recycled+=1

    @staticmethod
    def _reset_worker_state(worker):
        worker._warm_state.invalidate()
        worker._last_conv_id=None
        worker._last_project_id=None

    async def _record_recycle_probe(self,driver):
        from .draft_recovery import readiness_flags_expression
        try:
            flags=await driver._js_strict(readiness_flags_expression(),timeout=2)
            if isinstance(flags,dict):
                # Allowlisted booleans only, never editor text or conversation IDs.
                self.last_recycle_probe={k:v for k,v in flags.items() if type(v) is bool}
                logger.info("Recycle readiness flags: %s",json.dumps(self.last_recycle_probe,sort_keys=True))
        except Exception:
            pass

    async def _finish_recovery(self,driver,lease):
        from .draft_recovery import inspect_fresh_or_draft
        from .dom_wait import wait_dom
        from .spa_navigation import blank_predicate
        from .draft_recovery import draft_probe
        lease.assert_identity()
        ready="()=>("+blank_predicate(False,None)+")()||!!("+draft_probe(False)+")()"
        if not await wait_dom(driver,ready,timeout=4):
            raise ModeUnavailable("Fresh state still unavailable")
        lease.assert_identity()
        await self._warm_blank(driver,lease,allow_navigation=False)

    async def recover_quarantined(self,slot):
        from .lock_resolver import MutationLock,resolve_mutation_lock
        driver,worker=self.tabs[slot]
        if not self.owns_worker_target(driver) or not driver.is_connected:
            raise RuntimeError("Quarantined target no longer connected or owned")
        try:
            self.guard.check()
            key=resolve_mutation_lock(driver,True)
            async with MutationLock(*key):
                if resolve_mutation_lock(driver,True)!=key:
                    raise ForegroundUnavailable("Quarantined target changed")
                async with self.foreground.scope(driver,preparation=True) as lease:
                    await self._finish_recovery(driver,lease)
        except Exception as exc:
            if not self.owns_worker_target(driver) or not driver.is_connected:
                raise
            await self._record_recycle_probe(driver)
            raise RecycleQuarantined("Quarantined target still not ready") from exc
        self._reset_worker_state(worker)
        self.warm_recycled+=1
        self.recycle_recovered+=1

    @staticmethod
    def warm_helpers_expression():
        return "typeof window.sendMessage==='function'&&typeof window.setChatGPTModel==='function'&&typeof window.getChatGPTModel==='function'&&(typeof window.CGPT?.status!=='function'||window.CGPT.status()?.busy!==true)"

    async def check_spare(self, slot):
        driver, _ = self.tabs[slot]
        target=driver.target_id
        if not self.owns_worker_target(driver) or not driver.is_connected:
            raise RuntimeError("Idle target disconnected or identity changed")
        await self.guard.verify_browser(driver)
        worker=self.tabs[slot][1]
        cid=getattr(worker,"_init_warm_conv",None)
        if cid:
            if not driver._is_url_at_conversation(await driver._js_strict("location.href",timeout=3),cid):
                raise RuntimeError("Warm conversation route not verified")
        else:
            from .draft_recovery import inspect_fresh_or_draft
            state=await inspect_fresh_or_draft(driver,False)
            if not state or state.get("blank") is not True:
                raise RuntimeError("Warm blank state not verified")
        if await driver._js_strict(self.warm_helpers_expression(),timeout=3) is not True:
            raise RuntimeError("Send or model helper unavailable or busy on warm tab")
        if not self.owns_worker_target(driver) or driver.target_id!=target:
            raise RuntimeError("Idle target changed during readiness probe")

    async def drop(self, slot):
        item = self.tabs.get(slot)
        if item is None:
            return
        driver, _ = item
        target_id = driver.target_id
        if target_id and not self.owns_worker_target(driver):
            raise RuntimeError("Refusing to close a non-unique or unowned target")
        await driver.close()
        if target_id:
            deadline = time.monotonic() + 5
            while True:
                reply = await self.outer._driver._browser_cdp("Target.getTargets", timeout=4)
                infos = reply.get("result", {}).get("targetInfos")
                if "error" in reply or not isinstance(infos, list):
                    raise RuntimeError("Owned target cleanup could not be verified")
                if not any(item.get("targetId") == target_id for item in infos):
                    break
                if time.monotonic() >= deadline:
                    raise RuntimeError("Owned target is still present after close")
                await asyncio.sleep(.2)
        self.tabs.pop(slot, None)


class RetireResponse(Exception):
    def __init__(self, response):
        self.response = response


class RestOwnedPool:
    def __init__(self, outer):
        cfg = outer._config
        if not cfg.server.require_api_key or len(cfg.server.api_keys) != 1:
            raise ValueError("Shared-profile pool requires exactly one authenticated API principal")
        self.outer = outer
        self.runtime = outer._kestrel
        self.guard = AccountGuard(outer._breakers)
        self.sizing = plan(
            requested=int(os.getenv("KESTREL_MAX_WORKERS","8")), max_workers=int(os.getenv("KESTREL_MAX_WORKERS","8")), min_workers=1, max_tabs=int(os.getenv("KESTREL_MAX_WORKERS","8"))+2, warm=int(os.getenv("KESTREL_WARM_SPARES","2")),
            memory_high=.8, reserve_mib=640, per_tab_mib=160, workers_per_cpu=2,
            cpu_limit=cpu_budget(), ram_limit=memory_budget(),
        )
        self.browser = OwnedDriverBrowser(outer, self.guard)
        self._resource_sample=None
        self._cpu_ratio=0.0
        self.pool = DynamicPool(
            self.browser, capacity=self.sizing["capacity"], idle_seconds=float(os.getenv("KESTREL_WORKER_IDLE_TTL","60")),
            memory_ratio=self.pressure_ratio, high=.8, low=.75,
            warm_spares=int(os.getenv("KESTREL_WARM_SPARES","2")), prepare_delay=0, evict_idle_on_demand=False,
            create_timeout=120, drop_timeout=15, fail_on_prepare=True,
            evict_idle_under_pressure=False, replenish_idle=False, eager_replenish=True,
            burst_reserve=0,
            recycle_idle=False,recycle_parallel=2,
            affinity_grace=1.0,recycle_timeout=45,critical=.90,
            adaptive=True,cpu_ratio=self.cpu_ratio,profile_resources=resources,
            submission_busy=lambda: bool(getattr(self.browser.foreground,"request_leases",0)),
            maintenance_allowed=lambda: not self.guard.auth_blocked and not self.guard.remaining() and self.outer._breakers.first_open() is None,
            protected_sessions=self.protected_sessions,
            pinned_sessions=lambda: self.tool_chats.protected(),
            prepare_parallel=int(os.getenv("KESTREL_WARMUP_PARALLEL","2")),
            prefer_live=os.getenv("KESTREL_LIVE_RENDERER_PRIORITY","1")=="1",
        )
        from .kestrel import bounded_int
        # A cold warmup can legitimately take over 20s. Share the existing
        # queue deadline instead of failing just before a worker is ready.
        self.pool_acquire_seconds = min(self.runtime.queue_seconds,
            bounded_int("KESTREL_POOL_ACQUIRE_SECONDS",30,1,600))
        self.engine = Dispatcher(
            workers=self.sizing["workers"], min_workers=1,
            queue_limit=self.runtime.limit, queue_timeout=self.runtime.queue_seconds,
            pressure=self.pressure_ratio, high=.90, low=.80,
        )
        self.runtime.dispatcher_status = self.status
        self.runtime.execution_mode = "async-owned-tab-pool"
        self.runtime.browser_workers = self.sizing["workers"]
        from .conversation_affinity import ConversationHistory, PendingToolChats
        tool_ttl=float(os.getenv("KESTREL_TOOL_PIN_TTL","21600"))
        self.tool_chats=PendingToolChats(lifetime=tool_ttl)
        from .local_affinity_state import state_path
        history_file=state_path(self.outer._config,"conversation-affinity.json")
        default_ttl=max(3600,tool_ttl) if tool_ttl>0 else float("inf")
        # A durable route should survive restarts beyond the six-hour
        # active-tool pin. Neither setting extends the lifetime of a tab.
        if history_file is not None:
            default_ttl=max(default_ttl,bounded_int("KESTREL_HISTORY_TTL_SECONDS",604800,3600,2592000))
        self.history = ConversationHistory(lifetime=default_ttl,state_file=history_file)
        self.history_matches = 0
        self.affinity_bindings = 0
        self.affinity_reuses = 0
        self.affinity_failures = 0
        self.prepared_conversations = 0
        self.prepare_reuses = 0
        self.prepare_errors = 0
        self.anchor_ready = False
        self.anchor_error = None
        self.auth_recoveries = 0
        self.anchor_recovery_attempts = 0
        self.supervisor_restart_state = "idle"

    def cpu_ratio(self):
        now=time.monotonic()
        old=self._resource_sample
        if old is not None and now-old[0]<.5:
            return self._cpu_ratio
        v=resources()
        usage=v.get("cpu_usage_usec")
        if isinstance(usage,int):
            if old is not None and usage>=old[1]:
                self._cpu_ratio=max(0,(usage-old[1])/((now-old[0])*1e6*max(.1,cpu_budget())))
            self._resource_sample=(now,usage)
        return self._cpu_ratio

    def pressure_ratio(self):
        if self.guard.remaining() or self.guard.auth_blocked or self.outer._breakers.first_open() is not None:
            return 1.0
        values = resources()
        current, limit = values["ram_bytes"], values["ram_limit_bytes"]
        return current / (limit or memory_budget()) if current is not None else 1.0

    async def _recover_anchor(self):
        driver=self.outer._driver
        if not driver.is_connected or self.guard.remaining():
            return False
        if self.guard.auth_blocked or self.outer._breakers.is_open(BreakerKind.AUTH_EXPIRED):
            # Recovery only after the actual sign-in tab is manually ready.
            # Do not navigate, solve verification or clear an unverified breaker.
            flags=await driver._js_strict(self.guard.readiness_expression(),timeout=4)
            if not isinstance(flags,dict) or not all(flags.get(k) is True for k in ("origin","signed_in","composer")) or flags.get("challenge") is not False or flags.get("login") is not False:
                return False
            if not await driver.recover_auth():
                return False
            self.guard.auth_blocked=False
            self.guard.auth_reason="auth_required"
            self.auth_recoveries+=1
        await self.guard.prepare_browser(driver,timeout=10)
        self.anchor_ready=True
        self.anchor_error=None
        if not self.pool.closed:
            await self.pool.start()
        return True

    async def _supervise(self):
        while True:
            await asyncio.sleep(15)
            if self.pool.closed:
                # Unknown browser state cannot be recovered in-place.
                return
            if self.pool.worker is not None and self.pool.worker.done():
                async with self.pool.cv:
                    self.pool.closed=True
                    self.pool.cv.notify_all()
                logger.error("Pool maintainer stopped; admission closed")
                return
            if not self.anchor_ready or self.guard.auth_blocked or self.outer._breakers.is_open(BreakerKind.AUTH_EXPIRED):
                if self.pool.leased or self.pool.creating or self.pool.recycling:
                    continue
                self.anchor_recovery_attempts+=1
                try:
                    async with asyncio.timeout(20):
                        await self._recover_anchor()
                except Exception as exc:
                    self.anchor_error=exc.with_traceback(None)
                    logger.info("Sign-in readiness recovery deferred: %s",type(exc).__name__)

    async def lifecycle(self, app):
        try:
            await self.guard.prepare_browser(self.outer._driver)
            self.anchor_ready=True
        except (AuthExpiredError, RateLimitError) as exc:
            self.anchor_error=exc.with_traceback(None)
            logger.warning("Account guard blocked pool preparation")
        except Exception as exc:
            self.anchor_error=exc.with_traceback(None)
            logger.warning("Existing sign-in target UI not ready; background supervisor will recheck")
        if self.anchor_ready:
            await self.pool.start()
        supervisor=asyncio.create_task(self._supervise())
        try:
            async with self.engine:
                yield
        finally:
            supervisor.cancel()
            await asyncio.gather(supervisor,return_exceptions=True)
            await self.pool.close()

    def status(self):
        return {
            **self.engine.status(),
            "max_tabs": self.pool.capacity,
            "anchor_ready": self.anchor_ready,
            "auth_recoveries": self.auth_recoveries,
            "anchor_recovery_attempts": self.anchor_recovery_attempts,
            "pool_worker_alive": self.pool.worker is not None and not self.pool.worker.done(),
            "supervisor_restart_state": self.supervisor_restart_state,
            "accepting_requests": self.can_accept() and self.runtime.inflight<self.runtime.limit,
            "operational_state": ("auth_required" if self.guard.auth_blocked else
                "cooldown" if self.guard.remaining() else "degraded" if self.pool.closed or self.pool.capacity_degraded() else
                "warming" if not self.is_ready() else "starved" if not self.pool.spares and not self.pool.leased else
                "busy" if self.pool.leased else "recovering" if self.pool.quarantined else "ready"),
            "owned_tabs": len(self.browser.tabs),
            "leased_tabs": len(self.pool.leased),
            "peak_leased_tabs": self.pool.peak_leased,
            "warm_spares": len(self.pool.spares),
            "warm_deficit": max(0,self.pool.warm_spares-len(self.pool.spares)),
            "recycling_tabs":len(self.pool.recycling),
            "warm_recycled":self.browser.warm_recycled,
            "recycle_full_navigation":self.browser.recycle_full_navigation,
            "recycle_recovered":self.browser.recycle_recovered,
            "last_recycle_probe":self.browser.last_recycle_probe,
            "quarantined_tabs":len(self.pool.quarantined),
            "quarantine_exhausted":sum(n>=4 for n in self.pool.quarantine_attempts.values()),
            "ready_for_new_chat":bool(self.pool.spares and self.pressure_ratio()<self.pool.critical and self.is_ready()),
            "pool_acquire_timeouts":self.pool.lifecycle_counts["acquire_timeout"],
            "warm_spares_desired": self.pool.desired_spares(),
            "warm_checking": self.pool.checking is not None,
            "browser_resources": resources(),
            "cpu_utilization_ratio":round(self.cpu_ratio(),3),
            "maintenance_parallel_limit":self.pool.maintenance_limit,
            "capacity_degraded":self.pool.capacity_degraded(),
            "warm_starvation_seconds":round(max(0,time.monotonic()-self.pool.deficit_since),3) if self.pool.deficit_since is not None else 0,
            "recent_pool_timeout":self.pool.last_acquire_timeout is not None and time.monotonic()-self.pool.last_acquire_timeout<60,
            "operation_resource_profiles":self.pool.phase_profiles,
            "slot_resource_profiles":self.pool.slot_profiles,
            "renderer_heap_estimates":{s:getattr(d,"_renderer_heap_estimate",None) for s,(d,_) in self.browser.tabs.items()},
            "profile_scope":"container deltas during slot operation; renderer JS heap is an estimate, not per-tab RSS or CPU attribution",
            "idle_owned_tabs": len(set(self.pool.owners) - self.pool.leased - self.pool.retiring - set(self.pool.quarantined)),
            "pool_waiting_requests": sum(self.pool.waiters.values()),
            "pool_acquire_timeout_seconds": self.pool_acquire_seconds,
            "pool_preparing": self.pool.creating or bool(self.pool.recycling),
            "warmup_inflight": len(self.pool.preparing),
            "warmup_parallel_limit": self.pool.prepare_parallel,
            "pool_retiring_tabs": len(self.pool.retiring),
            "idle_ttl_seconds": self.pool.idle_seconds,
            "tool_pinned_chats": len(self.tool_chats.protected()),
            "pending_tool_calls": sum(len(ids) for ids,_ in self.tool_chats.pending.values()),
            "tool_pin_ttl_seconds": self.tool_chats.lifetime,
            "prepared_conversations": self.prepared_conversations,
            "prepare_reuses": self.prepare_reuses,
            "prepare_errors": self.prepare_errors,
            "ui_execution_mode": self.browser.foreground.mode,
            "background_activations": getattr(self.browser.foreground, "background_activations", 0),
            "peak_background_leases": getattr(self.browser.foreground, "peak_background_leases", 0),
            "active_background_leases": getattr(self.browser.foreground, "request_leases", 0),
            "background_focus_reuses": getattr(self.browser.foreground, "background_focus_reuses", 0),
            "background_focus_setups": getattr(self.browser.foreground, "background_focus_setups", 0),
            "warm_focus_preparations": getattr(self.browser.foreground, "warm_focus_preparations", 0),
            "warm_draft_recoveries": self.browser.warm_draft_recoveries,
            "last_prepare_probe":self.browser.last_prepare_probe,
            "warm_blank_verified": self.browser.warm_blank_verified,
            "foreground_activations": self.browser.foreground.activations,
            "foreground_focus_reuses": self.browser.foreground.focus_reuses,
            "foreground_failures": self.browser.foreground.failures,
            "history_matches": self.history_matches,
            "affinity_bindings": self.affinity_bindings,
            "affinity_reuses": self.affinity_reuses,
            "affinity_failures": self.affinity_failures,
            "pool_hits": self.pool.hits,
            "pool_warm_hits": self.pool.warm_hits,
            "pool_lifecycle": self.pool.diagnostics(),
            "pool_created": self.pool.created,
            "pool_evictions": self.pool.evictions,
            "warm_spares_target": self.pool.warm_spares,
            "pool_pressure": self.pool.pressure,
            "pool_closed": self.pool.closed,
            "pool_prepare_failures": self.pool.prepare_failures,
            "pool_cleanup_failures": self.pool.cleanup_failures,
            "rate_limit_cooldown_seconds": self.guard.remaining(),
            "auth_blocked": self.guard.auth_blocked,
            "sizing": self.sizing,
        }

    def can_accept(self):
        return (
            self.anchor_ready and self.pool.worker is not None and not self.pool.worker.done()
            and not self.pool.closed and not self.engine.closed and not self.guard.auth_blocked
            and not self.guard.remaining() and self.outer._breakers.first_open() is None
            and (self.pool.creating or bool(self.pool.recycling) or any(
                self.browser.tabs[s][0].is_connected
                for s in set(self.pool.spares) | set(self.pool.owners)
                if s in self.browser.tabs and s not in self.pool.retiring and s not in self.pool.quarantined
            ))
        )
    def is_ready(self):
        return self.can_accept() and any(
            self.browser.tabs[s][0].is_connected
            for s in set(self.pool.spares)|set(self.pool.owners)
            if s in self.browser.tabs and s not in self.pool.retiring and s not in self.pool.quarantined
        )

    def health(self):
        state=self.status()
        return {"ready":self.is_ready(),**state,
                "capacity_degraded":bool(state["capacity_degraded"] or state["quarantine_exhausted"])}

    def protected_sessions(self):
        from .json_bridge import enabled
        protected = set(self.engine.active) | {job.session for job in self.engine.pending}
        if enabled():
            now = self.pool.clock()
            protected.update(key for slot, key in self.pool.owners.items()
                             if key.startswith("conversation:")
                             and now < self.pool.last_used.get(slot, now) + self.pool.idle_seconds)
        return protected

    @staticmethod
    def session_key(body):
        if not isinstance(body, dict):
            raise ValueError("Request body must be an object")
        conversation = body.get("conversation_id")
        if conversation is not None:
            if not isinstance(conversation, str) or not ID_RE.fullmatch(conversation):
                raise ValueError("conversation_id must be a UUID, not a URL")
            return "conversation:" + conversation.lower()
        # Equivalent new requests remain serial; no client-supplied identity is trusted.
        material = {k:v for k,v in body.items() if k != "stream"}
        return "new:" + hashlib.sha256(json.dumps(
            material, sort_keys=True, ensure_ascii=False, separators=(",", ":")
        ).encode()).hexdigest()

    @staticmethod
    def error(status, code, message, retry_after=None):
        return RestDriverQueue.error(status, code, message, retry_after)

    def guard_response(self):
        try:
            self.guard.check()
        except RateLimitError as exc:
            return self.error(429, "rate_limit_exceeded", str(exc), exc.retry_after)
        except AuthExpiredError as exc:
            return self.outer._error_response(exc)
        if not self.outer._driver.is_connected:
            return self.error(503, "browser_disconnected", "Browser connection unavailable; message not submitted")
        if not self.anchor_ready and self.anchor_error is not None:
            return self.outer._error_response(self.anchor_error)
        if self.pool.closed:
            return self.error(503, "pool_unavailable", "Browser pool unavailable; message not submitted")
        if self.outer._breakers.first_open() is not None:
            return self.error(503, "circuit_open", "Browser circuit open; message not submitted")
        return None

    @staticmethod
    def safe_preload_expression():
        composer = selectors()["composer"]
        editor = visible_editor(json.dumps(composer["editor"] + ", " + composer["fallback"]))
        return (
            "(()=>{const e=" + editor + ";"
            "return location.origin==='https://chatgpt.com'&&!!e&&"
            "(e.isContentEditable||e.tagName==='TEXTAREA')&&"
            "!e.matches(':disabled,[aria-disabled=true],[readonly]')&&"
            "!(e.value||e.textContent||'').trim()&&"
            "!document.querySelector('[data-testid=stop-button],[data-testid*=attachment],[data-testid*=file-preview]')&&"
            "![...document.querySelectorAll('input[type=file]')].some(x=>x.files?.length);})()"
        )

    async def _wait_preload_pressure(self,deadline):
        # Preload is heavier than ordinary chat. Keep its existing 80%
        # threshold but allow transient pressure to subside within the
        # shared acquisition budget; never extend that deadline.
        waited=False
        while True:
            if (error:=self.guard_response()) is not None:
                return error
            remaining=deadline-time.monotonic()
            if remaining<=0:
                self.pool.lifecycle_counts["preload_pressure_timeout"]+=1
                return self.error(503,"resource_pressure","Preload resource deadline exceeded; message not submitted")
            if self.pressure_ratio()<.8:
                return None
            if not waited:
                self.pool.lifecycle_counts["preload_pressure_waited"]+=1
                waited=True
            await asyncio.sleep(min(.15,remaining))

    async def prepare_conversation(self, request):
        """Explicit authenticated preload of one known conversation, without sending."""
        if (error := self.outer._check_auth(request)) is not None:
            return error
        if (error := self.guard_response()) is not None:
            return error
        try:
            body = await request.json()
            if not isinstance(body, dict) or set(body) != {"conversation_id"}:
                raise ValueError("Expected conversation_id only")
            cid = body["conversation_id"]
            if not isinstance(cid, str) or not ID_RE.fullmatch(cid):
                raise ValueError("Invalid conversation UUID")
            cid = cid.lower()
            key = self.session_key({"conversation_id": cid})
        except (ValueError, TypeError):
            return self.error(400, "invalid_request", "Expected a conversation UUID only")
        if not self.can_accept():
            return self.error(503, "pool_not_ready", "Browser pool not ready; no message submitted")
        started = time.monotonic()

        async def run(job):
            from .api_server import MutationLock, resolve_mutation_lock
            if (error := self.guard_response()) is not None:
                return error
            remaining = self.runtime.queue_seconds - (time.monotonic() - job.created)
            if remaining <= 0:
                return self.error(503, "queue_timeout", "Preload queue deadline exceeded")
            acquisition_deadline=time.monotonic()+min(remaining,self.pool_acquire_seconds)
            if (error:=await self._wait_preload_pressure(acquisition_deadline)) is not None:
                return error
            try:
                async with self.pool.lease(session=key, timeout=max(.001,acquisition_deadline-time.monotonic())) as (slot, worker):
                    if (error := self.guard_response()) is not None:
                        return error
                    driver = self.browser.tabs[slot][0]
                    if worker._recovery.dirty:
                        raise RuntimeError("Dirty browser cannot be preloaded")
                    port, target = resolve_mutation_lock(driver, True)
                    async with MutationLock(port, target):
                        if resolve_mutation_lock(driver, True) != (port, target):
                            raise RuntimeError("Owned target changed")
                        if (error := self.guard_response()) is not None:
                            return error
                        if (error:=await self._wait_preload_pressure(acquisition_deadline)) is not None:
                            return error
                        await self.guard.verify_browser(driver)
                        previous = await driver._js_strict("location.href", timeout=3)
                        reused = driver._is_url_at_conversation(previous, cid)
                        if not reused and await driver._js_strict(self.safe_preload_expression(), timeout=3) is not True:
                            # Leave any unsent draft or ongoing turn untouched.
                            self.prepare_errors += 1
                            return self.error(409, "unsafe_preload", "Current tab is not empty and idle; not navigated")
                        async with self.browser.foreground.scope(driver):
                            async with self.browser.foreground.navigation_scope(driver,cid):
                                await driver.navigate_conversation(cid)
                        await self.guard.verify_browser(driver)
                        if not driver._is_url_at_conversation(await driver._js_strict("location.href", timeout=3), cid):
                            raise RuntimeError("Prepared conversation route mismatch")
                        self.prepared_conversations += 1
                        if reused:
                            self.prepare_reuses += 1
                        return web.json_response({
                            "ready": True, "conversation_id": cid, "reused": reused,
                            "idle_ttl_seconds": self.pool.idle_seconds,
                            "prepare_ms": round((time.monotonic()-started)*1000,3),
                            "message_submitted": False,
                        })
            except Exception as exc:
                self.prepare_errors += 1
                logger.warning("Conversation preload failed: %s", type(exc).__name__)
                if (error := self.guard_response()) is not None:
                    return error
                return self.error(503, "prepare_failed", "Conversation preload could not be verified; no message submitted")

        try:
            response, _ = await self.engine.submit(key, run)
            return response
        except (Busy, QueueTimeout):
            return self.error(503, "prepare_busy", "Preload queue unavailable; no message submitted")

    async def handle(self, request, handler):
        if (error := self.outer._check_auth(request)) is not None:
            return error
        if (error := self.guard_response()) is not None:
            return error
        try:
            from . import json_bridge
            from .responses_adapter import load_chat
            body = await load_chat(request)
            from .api_contract import validate_chat
            if (error := validate_chat(body)) is not None:
                return error
            key = self.session_key(body)
            scope = match = completed_retry = None
            authorization = request.headers.get("Authorization")
            if json_bridge.enabled() and authorization:
                from .model_modes import resolve_mode
                model, temporary, _ = resolve_mode(
                    body.get("model", self.outer._config.chatgpt.default_model),
                    body.get("temporary_chat", self.outer._temporary_default))
                project = (body.get("project_id") or body.get("gizmo_id")
                           or (body.get("metadata") or {}).get("project_id")
                           or self.outer._config.chatgpt.default_project_id)
                if not temporary and not project:
                    scope = (authorization, "normal-chat")
                    failed_turn=self.history.failed_turn(scope,body["messages"])
                    if failed_turn and (not key.startswith("conversation:") or (failed_turn[0] and key=="conversation:"+failed_turn[0])):
                        delay=self.history.completed_turn_recovery_delay(failed_turn)
                        if delay is None or delay>0 or json_bridge.uses_plain_text(body):
                            from .api_errors import make_error
                            return make_error(422,"duplicate_failed_request",
                                "The identical completed turn is cooling down or its conversation is ambiguous; no new message was sent.",
                                submitted=False,stage="conversation_history",original_error_code="invalid_model_json",
                                original_request_id=failed_turn[2],original_message_submitted=True,response_completed=True,
                                conversation_id=failed_turn[0],remaining_seconds=max(1,int(delay if delay is not None else min(300,failed_turn[1]-time.monotonic()))+1))
                        completed_retry=failed_turn
                    match = ((completed_retry[0],len(body["messages"])) if completed_retry
                             else self.history.match(scope, body["messages"]))
                    if match and key.startswith("conversation:") and key != "conversation:" + match[0]:
                        from .api_errors import make_error
                        return make_error(409,"conversation_identity_conflict",
                            "Explicit conversation_id conflicts with verified history; no message was sent.",
                            submitted=False,stage="conversation_history",conversation_id=match[0])
                    if match:
                        key = "conversation:" + match[0]
                    elif (os.getenv("KESTREL_STRICT_CONTINUATION","1")=="1" and
                          self.history.unresolved_continuation(scope,body["messages"])):
                        from .api_errors import make_error
                        return make_error(409,"conversation_identity_required",
                            "Previous history cannot be matched safely. Supply the exact verified history, or the original conversation_id with only the new input. No message was sent.",
                            submitted=False,stage="conversation_history")
                    blocked=self.history.blocked(scope,body["messages"],match)
                    if blocked and (not key.startswith("conversation:") or not blocked[0] or key=="conversation:"+blocked[0]):
                        from .api_errors import make_error
                        return make_error(409,"conversation_recovery_required",
                            "A prior browser turn may have been submitted. No new message was sent; inspect the original conversation before continuing.",
                            submitted=False,stage="conversation_history",original_request_id=blocked[2],
                            conversation_id=blocked[0],original_message_submitted=None)
        except (ValueError, TypeError, RecursionError):
            from .kestrel import audit_event
            audit_event("validation",outcome="invalid_json_or_identifier")
            return self.error(400, "invalid_request", "Invalid request JSON or conversation identifier")
        if not self.can_accept():
            return self.error(503, "pool_not_ready", "Browser pool not ready; message not submitted")
        self.outer._request_count += 1
        mark("queue_enter")

        async def run(job):
            mark("dispatcher_admitted")
            if (error := self.guard_response()) is not None:
                return error
            remaining = self.runtime.queue_seconds - (time.monotonic() - job.created)
            if remaining <= 0:
                mark("queue_expired")
                return self.error(503, "queue_timeout", "Queue deadline exceeded; message not submitted")
            try:
                had_owner = key in self.pool.owners.values()
                mark("pool_acquire_start")
                async with self.pool.lease(session=key, timeout=min(remaining,self.pool_acquire_seconds)) as (slot, worker):
                    mark("pool_acquire_end")
                    from .kestrel import audit_event
                    audit_event("worker_assigned",worker_id=slot)
                    if (error := self.guard_response()) is not None:
                        return error
                    if match:
                        if completed_retry:
                            # Recheck under the conversation lease, before a
                            # recovery-only send. Do not reuse a stale record.
                            if (self.history.failed_turn(scope,body["messages"])!=completed_retry
                                    or self.history.completed_turn_recovery_delay(completed_retry)!=0):
                                return self.error(409,"conversation_history_advanced",
                                                  "Completed failure changed while queued; message not submitted")
                            request["kestrel_completed_turn_recovery"]=True
                            audit_event("completed_turn_recovery_admitted",original_request_id=completed_retry[2])
                        elif self.history.match(scope, body["messages"]) != match:
                            return self.error(409, "conversation_history_advanced",
                                              "Conversation advanced while queued; message not submitted")
                        request["kestrel_history_match"] = match
                        self.history_matches += 1
                        import os
                        refresh=not completed_retry and self.history.context_refresh(scope,body["messages"],match)
                        if refresh:
                            request["kestrel_context_refresh"]=True
                            audit_event("conversation_context_refreshed",conversation_id=match[0])
                        if not completed_retry and not refresh and os.getenv("KESTREL_CONTEXT_PRISM", "1") == "1":
                            reference = self.history.catalog_reference(scope, body["messages"], match, body)
                            if reference:
                                request["kestrel_tool_catalog_reference"] = reference
                    before = worker._successful_responses
                    # Commit a fingerprint-only reservation before a possible
                    # browser submission. A process restart cannot make an
                    # in-flight request look like a verified old prefix.
                    if scope is not None:
                        blocked=self.history.blocked(scope,body["messages"],match)
                        if blocked:
                            from .api_errors import make_error
                            return make_error(409,"conversation_recovery_required",
                                "Previous browser turn is not verified; no message was sent.",
                                submitted=False,stage="conversation_history",original_request_id=blocked[2],
                                conversation_id=blocked[0])
                        if not self.history.reserve(scope,body["messages"],match,
                                key.removeprefix("conversation:") if key.startswith("conversation:") else None,
                                (active_trace.get() or {}).get("id")):
                            return self.error(503,"conversation_state_unavailable","Local conversation state could not be saved; no message was submitted")
                    try:
                        response = await worker._handle_chat(request)
                    except asyncio.CancelledError:
                        if scope is not None:
                            trace_state=active_trace.get() or {}
                            marks=trace_state.get("marks",{})
                            uncertain="submitted" in marks or ("send_attempt" in marks and not trace_state.get("ui_rate_limit_no_send"))
                            self.history.resolve_reservation(scope,body["messages"],retain=uncertain,uncertain_cid=trace_state.get("bridge_uncertain_conversation_id"))
                        raise
                    if scope is not None and worker._successful_responses<=before:
                        trace_state=active_trace.get() or {}
                        marks=trace_state.get("marks",{})
                        known_cid=trace_state.get("bridge_failed_conversation_id")
                        uncertain_cid=trace_state.get("bridge_uncertain_conversation_id")
                        uncertain=("submitted" in marks or ("send_attempt" in marks and not trace_state.get("ui_rate_limit_no_send")))
                        # Clear a definite pre-send failure only; known
                        # completed invalid turns are resolved after recording.
                        self.history.resolve_reservation(scope,body["messages"],retain=uncertain or bool(known_cid),
                            uncertain_cid=known_cid or uncertain_cid)
                    if worker._successful_responses > before:
                        self.outer._successful_responses += worker._successful_responses - before
                        self.outer._last_successful_send_at = worker._last_successful_send_at
                    if worker._last_error:
                        self.outer._last_error = worker._last_error
                    if worker._recovery.dirty or response.get("send_failed", False):
                        trace=active_trace.get() or {}
                        failed_cid=trace.get("bridge_failed_conversation_id")
                        # Verified complete output with invalid JSON is a
                        # protocol failure, not a lost browser connection.
                        # Retain this exact route if it can be revalidated,
                        # and save the submitted prefix without its bad reply.
                        if (scope is not None and isinstance(failed_cid,str) and ID_RE.fullmatch(failed_cid)
                            and not trace.get("bridge_catalog_input_unverified")
                            and (not key.startswith("conversation:") or key=="conversation:"+failed_cid.lower())):
                            try:
                                driver=self.browser.tabs[slot][0]
                                if (not self.browser.owns_worker_target(driver) or not driver.is_connected
                                    or not driver._is_url_at_conversation(await driver._js_strict("location.href",timeout=3),failed_cid)):
                                    raise RuntimeError("Failed turn route not verified")
                                # Record even if the UI is still settling.
                                if not self.history.remember_failed_turn(scope,body["messages"],failed_cid.lower(),trace.get("id")):
                                    raise RuntimeError("Failed turn ledger not persisted")
                                self.history.resolve_reservation(scope,body["messages"])
                                audit_event("context_failed_turn_recorded",conversation_id=failed_cid)
                                record=self.history.failed_turn(scope,body["messages"])
                                if (self.history.completed_turn_recovery_delay(record) is not None
                                        and not self.history.blocked(scope,body["messages"],match)
                                        and record[0]==failed_cid.lower()):
                                    from .completed_turn_recovery import mark_recovery_eligible
                                    mark_recovery_eligible(response)
                                # A finished SSE can precede the editor becoming idle.
                                # Keep the existing turn only after the same
                                # document, route and socket settle naturally.
                                target,socket=driver.target_id,driver._ws
                                route=await driver._js_strict("location.href",timeout=3)
                                doc=await driver._js_strict("performance.timeOrigin",timeout=3)
                                if (not driver._is_url_at_conversation(route,failed_cid)
                                        or type(doc) not in (int,float)):
                                    raise RuntimeError("Failed turn document not verified")
                                from .kestrel import bounded_int
                                settled=await wait_completed_ui(driver,target=target,socket=socket,
                                    cid=failed_cid,route=route,document=doc,
                                    predicate=self.safe_preload_expression(),guard=self.guard,
                                    purpose="retain_failed_turn",
                                    timeout=bounded_int("KESTREL_COMPLETED_UI_SETTLE_SECONDS",10,1,30))
                                if settled!="ready":
                                    audit_event("context_failed_turn_retention_blocked",reason=settled)
                                    raise RuntimeError("Failed turn UI not idle")
                                if not await self.pool.rebind(slot,key,"conversation:"+failed_cid.lower()):
                                    raise RuntimeError("Failed turn affinity conflict")
                                worker._recovery.dirty=False
                                audit_event("context_failed_turn_retained",conversation_id=failed_cid)
                                return response
                            except Exception:
                                audit_event("context_failed_turn_retired",reason="ui_or_identity_unverified")
                        # Keep the prior verified fingerprint, but the
                        # durable reservation blocks its unsafe reuse.
                        if (self.history.store.path is None and key.startswith("conversation:")
                            and ("submitted" in trace.get("marks",{}) or "send_attempt" in trace.get("marks",{}))):
                            self.history.forget(key.removeprefix("conversation:"))
                        raise RetireResponse(response)
                    if worker._successful_responses > before:
                        # Bind only the server-observed public conversation of a
                        # successful response, never a caller-provided alias or
                        # a temporary chat. Recheck the live route before reuse.
                        cid = worker._last_conv_id
                        if isinstance(cid, str) and ID_RE.fullmatch(cid):
                            target_key = "conversation:" + cid.lower()
                            try:
                                driver = self.browser.tabs[slot][0]
                                valid = driver._is_url_at_conversation(
                                    await driver._js_strict("location.href", timeout=3), cid)
                                reply = response.pop("kestrel_history_reply", None)
                                def fail_delivery(code,message,status):
                                    from .api_errors import make_error
                                    error=make_error(status,code,message,submitted=True,
                                                     stage="conversation_history",conversation_id=cid)
                                    if not response.prepared:return error
                                    from .responses_adapter import stream_error
                                    from .api_audit import error_fields
                                    payload=json.loads(error.text)
                                    response["bridge_pending_sse"]=(stream_error(payload["error"])
                                        if response.get("bridge_responses_sse") else
                                        ("data: "+json.dumps(payload,ensure_ascii=True)+"\n\n").encode())
                                    response["send_failed"]=True
                                    if (t:=active_trace.get()) is not None:
                                        t["bridge_stream_error"]=error_fields(error)
                                        t["bridge_delivery_state"]="buffered_error"
                                    return response
                                if not valid or (key.startswith("conversation:") and target_key != key):
                                    if reply is not None:
                                        response=fail_delivery("conversation_route_unverified",
                                            "Conversation URL changed before terminal delivery; no automatic replay.",502)
                                    raise RuntimeError("Conversation affinity route mismatch")
                                if reply is not None:
                                    if scope is not None:
                                        reference = request.get("kestrel_tool_catalog_reference") or {}
                                        catalog_unverified=bool((active_trace.get() or {}).get("bridge_catalog_input_unverified"))
                                        if catalog_unverified:
                                            audit_event("tool_catalog_refresh_required",reason="input_integrity")
                                        if not self.history.commit_turn(scope, body["messages"], reply, cid.lower(),
                                            body=None if catalog_unverified else body,
                                            catalog_reuses=0 if (active_trace.get() or {}).get("bridge_catalog_supplied")
                                            else reference.get("reuse_count", 0)):
                                            response=fail_delivery("conversation_state_unavailable",
                                                "Conversation completed but its durable route could not be saved.",503)
                                            raise RuntimeError("Conversation state commit failed")
                                    self.tool_chats.update(cid.lower(),body["messages"],reply)
                                if not await self.pool.rebind(slot, key, target_key):
                                    raise RuntimeError("Conversation affinity owner conflict")
                                if key != target_key:
                                    self.affinity_bindings += 1
                                elif had_owner:
                                    self.affinity_reuses += 1
                            except Exception:
                                self.affinity_failures += 1
                                # The response has already succeeded. Preserve it,
                                # but retire uncertain local state; never resend.
                                raise RetireResponse(response)
                    return response
            except RetireResponse as exc:
                return exc.response
            except TimeoutError:
                if (error := self.guard_response()) is not None:
                    return error
                self.pool.lifecycle_counts["acquire_timeout"]+=1
                self.pool.last_acquire_timeout=time.monotonic()
                from .kestrel import mark_label
                mark_label("timeout_stage","pool_acquire")
                mark("queue_expired")
                return self.error(503, "pool_timeout", "Browser pool deadline exceeded; no automatic retry")
            except Exception as exc:
                logger.warning("Owned pool operation failed: %s", type(exc).__name__)
                if (error := self.guard_response()) is not None:
                    return error
                return self.outer._error_response(exc)
            finally:
                trace = active_trace.get()
                if trace:
                    marks = trace["marks"]
                    if "submitted" in marks:
                        job.status = "submitted"
                    elif "send_start" in marks:
                        job.status = "unknown"

        try:
            response, _ = await self.engine.submit(key, run)
            return response
        except Busy:
            return self.error(503, "queue_full", "Local queue capacity reached; message not submitted")
        except QueueTimeout:
            mark("queue_expired")
            return self.error(503, "queue_timeout", "Local queue deadline exceeded; message not submitted")
