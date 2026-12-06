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
from contextlib import asynccontextmanager

from aiohttp import web

from .async_dispatch import Busy, Dispatcher, QueueTimeout, resources
from .breakers import BreakerKind
from .cdp_driver import AuthExpiredError, CDPDriver, CDPJSError, RateLimitError, is_rate_limited_text
from .dynamic_pool import DynamicPool
from .kestrel import active_trace, mark
from .model_modes import ID_RE, ModeUnavailable, ForegroundUnavailable
from .selectors import selectors, visible_editor
from .pool_scaling import cpu_budget, memory_budget, plan
from .rest_driver_queue import RestDriverQueue

logger = logging.getLogger(__name__)


class AccountGuard:
    def __init__(self, breakers):
        self.breakers = breakers
        self.cooldown_until = 0.0
        self.auth_blocked = False

    def remaining(self):
        return max(0, math.ceil(self.cooldown_until - time.monotonic()))

    def note_rate_limit(self, seconds):
        self.cooldown_until = max(self.cooldown_until, time.monotonic() + max(1, int(seconds)))

    def block_auth(self):
        self.auth_blocked = True
        self.breakers.trip(BreakerKind.AUTH_EXPIRED, "Browser authentication or verification required")

    def check(self):
        if self.auth_blocked or self.breakers.is_open(BreakerKind.AUTH_EXPIRED):
            raise AuthExpiredError("Current browser requires manual authentication or verification")
        if (remaining := self.remaining()) > 0:
            exc = RateLimitError(retry_after=remaining)
            exc.local_cooldown = True
            raise exc

    @staticmethod
    def readiness_expression():
        composer = selectors()["composer"]
        editor = visible_editor(json.dumps(composer["editor"] + ", " + composer["fallback"]))
        return (
            "(()=>{const e=" + editor + ";"
            "const p=[...document.querySelectorAll('button[aria-label=\"Select ChatGPT model\"]')]"
            ".find(x=>x.getClientRects().length&&getComputedStyle(x).visibility==='visible');"
            "return {origin:location.origin==='https://chatgpt.com',"
            "signed_in:!!p&&!p.matches(':disabled,[aria-disabled=true]'),"
            "composer:!!e&&(e.isContentEditable||e.tagName==='TEXTAREA')"
            "&&!e.matches(':disabled,[aria-disabled=true],[readonly]'),"
            "challenge:!!document.querySelector('#challenge-form,#cf-challenge-running,iframe[src*=\"challenges.cloudflare.com\"]'),"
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
        if flags.get("challenge") is True or flags.get("login") is True:
            self.block_auth()
            raise AuthExpiredError("Current browser requires manual authentication or verification")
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

    async def prepare_browser(self, driver, timeout=50, poll=.35):
        # Do not navigate while the ordinary home shell is hydrating.
        started = time.monotonic()
        deadline = started + timeout
        while (remaining := deadline - time.monotonic()) > 0:
            try:
                async with asyncio.timeout(remaining):
                    if await self.observe_browser(driver):
                        logger.info("Owned UI ready after %.3fs", time.monotonic() - started)
                        return
            except (CDPJSError, TimeoutError):
                pass
            await asyncio.sleep(min(poll, max(0, deadline - time.monotonic())))
        raise ModeUnavailable("Model picker and editable composer did not become ready")

    async def verify_browser(self, driver, *, require_focus=False):
        if not await self.observe_browser(driver, require_focus=require_focus):
            raise ModeUnavailable("Model picker and editable composer are not ready")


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

    @asynccontextmanager
    async def scope(self, driver):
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
        self.active[target] = lease
        self.peak_background_leases = max(self.peak_background_leases, len(self.active))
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
                self.background_activations += 1
                driver._foreground_lease = lease
                mark("foreground_ready")
            except Exception:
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




class OwnedDriverBrowser:
    """Own only the newly created tabs; the adopted sign-in tab is never leased."""
    def __init__(self, outer, guard):
        self.outer = outer
        self.guard = guard
        self.tabs = {}
        mode = os.getenv("KESTREL_UI_EXECUTION_MODE", "foreground")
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

        driver = CDPDriver(
            cdp_port=self.config.chrome.cdp_port, tab_mode="owned",
            instance_id=f"kestrel-rest-worker-{self.config.chrome.cdp_port}-{slot}",
            breakers=self.outer._breakers, parallel_tabs=True,
            register_owned=False, owned_model_home=False, owned_ui_prepare=self.guard.prepare_browser,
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
        except BaseException:
            try:
                await self.drop(slot)
            except Exception:
                logger.error("Owned driver creation cleanup could not be verified")
            raise

    async def prepare(self, slot):
        driver, _ = self.tabs[slot]
        await self.guard.verify_browser(driver)

    async def drop(self, slot):
        item = self.tabs.get(slot)
        if item is None:
            return
        driver, _ = item
        target_id = driver.target_id
        if target_id and target_id == self.outer._driver.target_id:
            raise RuntimeError("Refusing to close the sign-in target")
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
            requested=2, max_workers=2, min_workers=1, max_tabs=2, warm=1,
            memory_high=.8, reserve_mib=640, per_tab_mib=160, workers_per_cpu=2,
            cpu_limit=cpu_budget(), ram_limit=memory_budget(),
        )
        self.browser = OwnedDriverBrowser(outer, self.guard)
        self.pool = DynamicPool(
            self.browser, capacity=self.sizing["capacity"], idle_seconds=300,
            memory_ratio=self.pressure_ratio, high=.8, low=.65,
            warm_spares=self.sizing["capacity"], prepare_delay=1, evict_idle_on_demand=True,
            create_timeout=70, drop_timeout=15, fail_on_prepare=True,
            evict_idle_under_pressure=True,
        )
        self.engine = Dispatcher(
            workers=self.sizing["workers"], min_workers=1,
            queue_limit=self.runtime.limit, queue_timeout=self.runtime.queue_seconds,
            pressure=self.pressure_ratio, high=.8, low=.65,
        )
        self.runtime.dispatcher_status = self.status
        self.runtime.execution_mode = "async-owned-tab-pool"
        self.runtime.browser_workers = self.sizing["workers"]
        self.affinity_bindings = 0
        self.affinity_reuses = 0
        self.affinity_failures = 0
        self.prepared_conversations = 0
        self.prepare_reuses = 0
        self.prepare_errors = 0

    def pressure_ratio(self):
        if self.guard.remaining() or self.guard.auth_blocked or self.outer._breakers.first_open() is not None:
            return 1.0
        values = resources()
        current, limit = values["ram_bytes"], values["ram_limit_bytes"]
        return current / limit if current is not None and limit else 1.0

    async def lifecycle(self, app):
        try:
            await self.guard.prepare_browser(self.outer._driver)
        except (AuthExpiredError, RateLimitError):
            logger.warning("Account guard blocked pool preparation")
        except Exception:
            logger.warning("Existing sign-in target UI could not be verified; pool admission stopped")
            self.pool.closed = True

        if not self.pool.closed:
            await self.pool.start()
        try:
            async with self.engine:
                yield
        finally:
            await self.pool.close()

    def status(self):
        return {
            **self.engine.status(),
            "max_tabs": self.pool.capacity,
            "owned_tabs": len(self.browser.tabs),
            "leased_tabs": len(self.pool.leased),
            "peak_leased_tabs": self.pool.peak_leased,
            "warm_spares": len(self.pool.spares),
            "idle_owned_tabs": len(set(self.pool.owners) - self.pool.leased - self.pool.retiring),
            "pool_waiting_requests": sum(self.pool.waiters.values()),
            "pool_preparing": self.pool.creating,
            "pool_retiring_tabs": len(self.pool.retiring),
            "idle_ttl_seconds": self.pool.idle_seconds,
            "prepared_conversations": self.prepared_conversations,
            "prepare_reuses": self.prepare_reuses,
            "prepare_errors": self.prepare_errors,
            "ui_execution_mode": self.browser.foreground.mode,
            "background_activations": getattr(self.browser.foreground, "background_activations", 0),
            "peak_background_leases": getattr(self.browser.foreground, "peak_background_leases", 0),
            "active_background_leases": len(getattr(self.browser.foreground, "active", {})),
            "foreground_activations": self.browser.foreground.activations,
            "foreground_focus_reuses": self.browser.foreground.focus_reuses,
            "foreground_failures": self.browser.foreground.failures,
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

    def is_ready(self):
        return (
            not self.pool.closed and not self.engine.closed and not self.guard.auth_blocked
            and not self.guard.remaining() and self.outer._breakers.first_open() is None
            and any(
                self.browser.tabs[s][0].is_connected
                for s in set(self.pool.spares) | set(self.pool.owners)
                if s in self.browser.tabs and s not in self.pool.retiring
            )
        )
    def health(self):
        return {"ready": self.is_ready(), **self.status()}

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
            return self.error(401, "auth_required", str(exc))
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
        if not self.is_ready():
            return self.error(503, "pool_not_ready", "Browser pool not ready; no message submitted")
        started = time.monotonic()

        async def run(job):
            from .api_server import MutationLock, resolve_mutation_lock
            if (error := self.guard_response()) is not None:
                return error
            remaining = self.runtime.queue_seconds - (time.monotonic() - job.created)
            if remaining <= 0:
                return self.error(503, "queue_timeout", "Preload queue deadline exceeded")
            if self.pressure_ratio() >= .8:
                return self.error(503, "resource_pressure", "Preload deferred due to resource pressure")
            try:
                async with self.pool.lease(session=key, timeout=remaining) as (slot, worker):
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
                        if self.pressure_ratio() >= .8:
                            return self.error(503, "resource_pressure", "Preload deferred due to resource pressure")
                        await self.guard.verify_browser(driver)
                        previous = await driver._js_strict("location.href", timeout=3)
                        reused = driver._is_url_at_conversation(previous, cid)
                        if not reused and await driver._js_strict(self.safe_preload_expression(), timeout=3) is not True:
                            # Leave any unsent draft or ongoing turn untouched.
                            self.prepare_errors += 1
                            return self.error(409, "unsafe_preload", "Current tab is not empty and idle; not navigated")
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
            body = await request.json()
            key = self.session_key(body)
        except (ValueError, TypeError):
            return self.error(400, "invalid_request", "Invalid request JSON or conversation identifier")
        if not self.is_ready():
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
                async with self.pool.lease(session=key, timeout=remaining) as (slot, worker):
                    mark("pool_acquire_end")
                    if (error := self.guard_response()) is not None:
                        return error
                    before = worker._successful_responses
                    response = await worker._handle_chat(request)
                    if worker._successful_responses > before:
                        self.outer._successful_responses += worker._successful_responses - before
                        self.outer._last_successful_send_at = worker._last_successful_send_at
                    if worker._last_error:
                        self.outer._last_error = worker._last_error
                    if worker._recovery.dirty or response.get("send_failed", False):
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
                                if not valid or (key.startswith("conversation:") and target_key != key):
                                    raise RuntimeError("Conversation affinity route mismatch")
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
                mark("queue_expired")
                return self.error(503, "pool_timeout", "Browser pool deadline exceeded; no automatic retry")
            except Exception as exc:
                logger.warning("Owned pool operation failed: %s", type(exc).__name__)
                if (error := self.guard_response()) is not None:
                    return error
                return self.error(503, "pool_unavailable", "Browser pool operation failed; no automatic retry")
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
