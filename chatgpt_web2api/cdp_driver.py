"""CDP Driver — browser automation via Chrome DevTools Protocol.

Connects to an existing Chrome instance via CDP websocket.
Provides typed primitives for:
  - Auth token management
  - JS evaluation
  - Page navigation
  - Message input via CDP Input.insertText
  - Response retrieval via conversation API
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import urllib.parse
import urllib.request
from collections.abc import AsyncIterator
from dataclasses import dataclass, replace

from .selectors import visible_editor
from .breakers import BreakerKind, BreakerRegistry
from .diagnostics import diagnose
from .lock_resolver import OwnedTabRequiredError

try:
    import websockets
except ImportError:
    raise ImportError("pip install websockets")

logger = logging.getLogger(__name__)


@dataclass
class StreamChunk:
    """A single streaming chunk."""

    delta: str
    finish_reason: str | None = None
    final_text: str | None = None
    replace_snapshot: bool = False


# Conservative fallback wait (seconds) when ChatGPT's pop-up gives no exact
# number (it usually says "a few minutes"). Chosen to be long enough to let
# a real cooldown clear but short enough that a transient blip recovers fast.
RATE_LIMIT_DEFAULT_RETRY_AFTER = 60

# Re-exported from backend_client (Phase 5 PR1 extraction) for back-compat.
# Canonical home is now backend_client.py.
from .backend_client import TOKEN_TTL_SECONDS  # noqa: E402,F401

# Phase 5 PR4: generation-completion stall window + rate-limit pop-up text
# matcher extracted into completion_detector.py; re-exported here for back-compat
# (is_rate_limited_text is imported from cdp_driver by api_server, chatgpt_dom,
# and tests). _RATE_LIMIT_PHRASES stays private to completion_detector.
from .completion_detector import (  # noqa: E402,F401
    PHASE_STALL_SECONDS,
    is_rate_limited_text,
)

# How long to wait (seconds) for a freshly-created owned tab to settle on
# chatgpt.com before refreshing the access token. ``_create_owned_tab`` only
# waits for the target's webSocketDebuggerUrl to appear in /json/list, which
# fires within milliseconds of Target.createTarget — well before the page has
# navigated to chatgpt.com. Calling ``_refresh_token`` on that cold tab races:
# the relative ``fetch('/api/auth/session')`` resolves against the wrong origin
# (e.g. about:blank) and returns an empty accessToken, tripping the auth gate
# and killing the whole MCP process on startup. Polling for readiness first
# (page on chatgpt.com + readyState !== 'loading') lets the fetch resolve
# correctly. 10s is generous for even a slow first load; the 0.5s poll cadence
# matches ``navigate_new_chat``.
_CONNECT_READY_TIMEOUT = 10

# ChatGPT composer / send-button selectors.
#
# Canonical home moved to chatgpt_dom.py in Phase 5 PR3; re-exported here for
# back-compat (tests import these from cdp_driver, and the navigation methods
# that stay here still reference them).
from .chatgpt_dom import (  # noqa: E402,F401
    COMPOSER_FALLBACK_SELECTOR,
    COMPOSER_SELECTOR,
    SEND_BUTTON_FALLBACK_SELECTOR,
    SEND_BUTTON_SELECTOR,
)

# ── P2: Navigation readiness probe ────────────────────────────────────────
#
# Co-designed with ChatGPT (vision-alignment cycle, conversation 6a4ebb2a).
# Replaces the opaque "ready composer" poll with a staged probe that captures
# WHICH readiness stage passed and which failed. When the poll fails, the
# error message names the stage (e.g. "url correct but composer not present")
# instead of the old "did not reach a ready composer within the timeout".
#
# Stages (each must pass for the next to matter):
#   url_correct → document_ready → app_shell_present → composer_present

@dataclass
class NavigationReadinessProbe:
    """Results of a single navigation-readiness probe poll.

    Captured each poll iteration so the caller can build a diagnostic error
    message naming the stage that failed. The JS probe evaluates all stages
    in one ``Runtime.evaluate`` call (no extra round-trips).
    """
    url: str
    ready_state: str
    app_shell_present: bool
    composer_present: bool

    @property
    def document_ready(self) -> bool:
        return self.ready_state == "complete"

    def is_ready(self, url_correct: bool) -> bool:
        """All stages passed — page loaded AND composer ready AND URL matches.

        ``url_correct`` is passed by the caller (it knows the target
        conversation_id; the probe doesn't).
        """
        return (
            url_correct
            and self.document_ready
            and self.app_shell_present
            and self.composer_present
        )

    def diagnostic_summary(self, url_correct: bool) -> str:
        """Human-readable description of which stage failed.

        Names the first failing stage so the error message points at the
        real problem instead of an opaque 'timeout'.
        """
        if not url_correct:
            return f"url displaced (got {self.url[:80]})"
        if not self.document_ready:
            return f"document still loading (readyState={self.ready_state})"
        if not self.app_shell_present:
            return "app shell not present (ChatGPT nav/sidebar missing)"
        if not self.composer_present:
            return "composer not present (selector did not match after page loaded)"
        return "all stages passed"


class RateLimitError(RuntimeError):
    """Raised when ChatGPT shows its 'Too many requests' rate-limit pop-up.

    Carries ``retry_after`` (seconds) so consumer layers can surface a
    standard OpenAI 429 with a ``Retry-After`` header, or an MCP structured
    result with a machine-readable wait. When the pop-up text is available,
    construct via :meth:`from_text` to parse the duration automatically.

    ChatGPT temporarily throttles rapid conversation access. When this fires
    the assistant never responds, so without detection ``send_and_stream``
    would spin for 60s and time out. Catching the pop-up lets callers fail
    fast with a clear, actionable message.
    """

    def __init__(
        self,
        message: str | None = None,
        retry_after: int = RATE_LIMIT_DEFAULT_RETRY_AFTER,
        *, source: str | None = None, retry_after_estimated: bool = False,
        not_submitted: bool = False,
    ) -> None:
        self.source=source
        self.retry_after_estimated=retry_after_estimated
        self.not_submitted=not_submitted
        if message is None:
            message = f"ChatGPT rate limit reached (Too many requests). Retry in {retry_after}s."
        super().__init__(message)
        self.retry_after = int(retry_after)

    @classmethod
    def from_text(cls, text: str) -> RateLimitError:
        """Build a RateLimitError, parsing the wait from the pop-up *text*."""
        retry_after = parse_retry_after(text)
        return cls(retry_after=retry_after)


class AuthExpiredError(RuntimeError):
    """Raised when the ChatGPT access token is stale or rejected (HTTP 401).

    Previously a 401 from /backend-api/* was silently swallowed (reads
    returned []/{}/'', send_and_stream blocked 60s then raised a generic
    "Timed out waiting for assistant response"). This error surfaces the
    real cause so callers can prompt re-login instead of misdiagnosing it
    as a timeout or empty data.
    """

    def __init__(self, message: str | None = None) -> None:
        if message is None:
            message = "ChatGPT session expired — re-login required"
        super().__init__(message)


class CloudflareChallengeError(AuthExpiredError):
    code = "cloudflare_challenge"

    def __init__(self):
        super().__init__("Cloudflare verification is required; complete it manually in the browser")


class GenerationStuckError(RuntimeError):
    """Raised when a generation stalls — no DOM progress within the stall window.

    Distinct from a *slow* generation (which keeps making progress and is
    allowed the full timeout). The ``phase`` and ``stalled_for_s`` attributes
    are machine-readable so MCP/REST layers can surface them in structured
    results; the message is for humans.

    - ``phase == "phase_1_appear"``: assistant message node never appeared.
    - ``phase == "phase_2_stream"``: streaming started but text stopped changing.

    P1 (2026-07-08): phase-2 stalls now carry richer structured fields for
    observability and caller-side reconciliation decisions:

    - ``stall_kind``: ``"first_content_timeout"`` (no text appeared within the
      first-content budget — common for reasoning models in the thinking phase)
      or ``"stream_idle_timeout"`` (text appeared then stopped progressing) or
      ``"hard_timeout"`` (absolute wall-clock cap exceeded).
    - ``model_class``: ``"reasoning"`` or ``"default"`` (from classify_model).
    - ``elapsed_seconds``: total time spent in phase-2 observation.
    - ``generation_active_signal``: whether a DOM thinking/generating indicator
      was present at the moment of the stall (advisory — a liveness hint).
    - ``turn_id``: the turn anchor's captured UUID if available, for caller-side
      reconciliation/retry of OBSERVATION (never retry the send).

    The structured fields are optional (keyword-only) so existing phase-1
    construction sites remain compatible. Callers should NEVER auto-retry the
    SEND on a phase-2 stall (the generation may still be running and would
    duplicate the message). Safe retry is observation-only: re-read the
    conversation and reconcile against the same turn.
    """

    def __init__(
        self,
        phase: str,
        stalled_for_s: float,
        *,
        stall_kind: str | None = None,
        model_class: str | None = None,
        elapsed_seconds: float | None = None,
        generation_active_signal: bool | None = None,
        turn_id: str | None = None,
    ) -> None:
        self.phase = phase
        self.stalled_for_s = float(stalled_for_s)
        # P1 structured fields (optional for back-compat with phase-1 sites).
        self.stall_kind = stall_kind
        self.model_class = model_class
        self.elapsed_seconds = float(elapsed_seconds) if elapsed_seconds is not None else None
        self.generation_active_signal = generation_active_signal
        self.turn_id = turn_id
        # Human-readable message includes the stall kind if available.
        kind_str = f" ({stall_kind})" if stall_kind else ""
        super().__init__(
            f"Generation stalled in {phase}{kind_str} for {stalled_for_s:.0f}s — no DOM progress"
        )


class CDPJSError(RuntimeError):
    """Raised by _js_strict when a JS evaluation fails (exceptionDetails or
    CDP-level error). The soft _js collapses these to "" silently; _js_strict
    surfaces them so callers can distinguish "the JS threw" from "the result
    is genuinely empty." Carries the raw exceptionDetails for diagnosis.
    """

    def __init__(self, message: str, details: dict | None = None) -> None:
        self.details = details or {}
        super().__init__(message)


class SendReadinessError(RuntimeError):
    """Raised when the composer / send-readiness path fails — no composer found,
    the composer wouldn't focus, or the send button didn't fire.

    Typed (not bare ``RuntimeError``) so the breaker wiring can classify it
    explicitly at the catch site as ``BreakerKind.COMPOSER_SEND_READINESS``
    rather than guessing from a string. Raised by ``_ensure_send_ready``,
    ``type_message``, and ``click_send``.
    """


class CDPReconnectError(RuntimeError):
    """Raised when CDP reconnect exhausts its 3-attempt backoff without
    re-establishing the websocket.

    Typed (not bare ``RuntimeError``) so the breaker wiring can classify it
    explicitly as ``BreakerKind.CDP_RECONNECT``.
    """


# Phrases ChatGPT uses in its rate-limit pop-up + the ``is_rate_limited_text``
# matcher moved to completion_detector.py (Phase 5 PR4); re-exported above.

def parse_retry_after(text: str, default: int = RATE_LIMIT_DEFAULT_RETRY_AFTER) -> int:
    """Extract a retry-after duration in seconds from ChatGPT's pop-up text.

    The pop-up usually says "Please wait a few minutes" with no exact number;
    in that case we return *default*. When an explicit number is present
    ("try again in 2 minutes", "wait 30 seconds"), parse and convert it.

    Words like "a few minutes" are deliberately NOT parsed to a specific value
    (they're vague); the conservative default is safer than guessing.
    """
    if not text:
        return default
    lowered = text.lower()

    # Look for "<n> minute(s)" or "<n> min", "<n> second(s)" / "<n> sec(s)".
    # Match digits or number words.
    _NUM_WORDS = {
        "one": 1,
        "two": 2,
        "three": 3,
        "four": 4,
        "five": 5,
        "six": 6,
        "seven": 7,
        "eight": 8,
        "nine": 9,
        "ten": 10,
    }

    def _to_num(token: str) -> int | None:
        if token.isdigit():
            return int(token)
        return _NUM_WORDS.get(token)

    # "<n> minute(s)" → seconds = n * 60
    m = re.search(
        r"(\d+|one|two|three|four|five|six|seven|eight|nine|ten)\s*(?:minutes?|mins?)", lowered
    )
    if m:
        n = _to_num(m.group(1))
        if n is not None:
            return n * 60

    # "<n> second(s)" / "<n> sec(s)"
    m = re.search(
        r"(\d+|one|two|three|four|five|six|seven|eight|nine|ten)\s*(?:seconds?|secs?)", lowered
    )
    if m:
        n = _to_num(m.group(1))
        if n is not None:
            return n

    return default


class CDPDriver:
    """Chrome DevTools Protocol driver for ChatGPT automation."""

    def __init__(
        self,
        cdp_port: int = 9222,
        tab_mode: str = "owned",
        instance_id: str | None = None,
        breakers: BreakerRegistry | None = None,
        *,
        parallel_tabs: bool = False,
        existing_target: str | None = None,
        register_owned: bool = True,
        owned_model_home: bool = False,
        owned_ui_prepare=None,
        submission_guard=None,
        owned_background=False,
    ) -> None:
        self.port = cdp_port
        self._submission_guard = submission_guard
        self._owned_background = owned_background
        self._foreground_lease = None
        self._owned_ui_prepare = owned_ui_prepare
        self._owned_home = "https://chatgpt.com/?model=auto" if owned_model_home else "https://chatgpt.com/"
        # PR4/5: when True, owned-tab creation is mandatory (no shared-tab
        # fallback) and the resolver grants per-target locks. Config validates
        # tab_mode=owned when this is True; here we just store the flag.
        self._parallel_tabs = parallel_tabs
        # Tab isolation strategy: "owned" creates a dedicated chatgpt.com tab
        # per driver (multi-session safe — two drivers get two DOMs). "adopt"
        # reuses an existing chatgpt.com tab (single-process compat). The
        # default is "owned" because adoption lets one session navigate
        # another's shared tab out from under it. See connect().
        self.tab_mode = tab_mode if tab_mode in ("owned", "adopt") else "owned"
        # Owned-tab registry (R3): persists this instance's owned tab so a
        # restarted process reclaims its OWN prior tab instead of orphaning it
        # and creating a new one. Reclaim is instance-scoped (never cross-
        # session adoption) and lease-protected (never steals a live owner's
        # tab). None disables the registry (e.g. adopt mode, tests).
        from .tab_registry import TabRegistry

        self.instance_id = instance_id or TabRegistry.derive_instance_id(cdp_port=cdp_port)
        self._tab_registry = TabRegistry(self.instance_id) if tab_mode == "owned" and register_owned else None
        self._heartbeat_task: asyncio.Task | None = None
        self._ws = None
        self._msg_id = 0
        self._access_token = ""
        self._user_name = ""
        self._token_fetched_at: float = 0.0
        # Observability for refresh attempts distinct from the last *accepted*
        # token time. _token_fetched_at advances only on a non-empty token;
        # _last_refresh_attempt_at advances on every fetch attempt (success
        # or fail), so backoff/diagnostics can distinguish "stale token, last
        # refresh tried Ns ago" from "never refreshed."
        self._last_refresh_attempt_at: float = 0.0
        self._current_conv_id: str | None = None
        self._current_model: str | None = None
        # CDP response routing (#7): id-keyed futures + background reader
        self._pending: dict[int, asyncio.Future] = {}
        self._reader_task: asyncio.Task | None = None
        # A2: unsolicited CDP event dispatch table. The reader loop consults
        # this for events without an id (Network.requestWillBeSent, etc.).
        # Handlers must be fast and non-blocking — the reader loop is the sole
        # ws.recv() consumer and resolves all pending command futures; heavy
        # work must be scheduled via loop.create_task. See CDPTransport._reader_loop.
        self._cdp_event_handlers: dict[str, callable] = {}
        from .console_diagnostics import ConsoleDiagnostics
        self._console_diagnostics=ConsoleDiagnostics(self)
        # A2: identity listener (network-event-driven UUID capture). Owned by
        # the driver (Layer 2), attached on connect/reconnect. Lazy-imported
        # at attach time to avoid a module-load circular dependency.
        self._identity_listener = None
        # Tab isolation: the targetId of the tab this driver is attached to.
        # _owns_target records whether *we* created it: only tabs we created are
        # closed in close(), so a driver that adopted an existing tab (e.g.
        # Chrome's launch tab) never closes a tab it didn't open — preventing
        # tab accumulation across service restarts while preserving the user's
        # open tabs on clean shutdown.
        self._target_id: str | None = existing_target
        self._existing_target = existing_target
        self._owns_target: bool = False
        # Phase 4 PR2: optional circuit-breaker registry. When set, failure
        # sites record/trip their kind and success sites clear failures /
        # recover half-open breakers. None = back-compat (tests, legacy
        # construction) — every recorder checks `if self._breakers:`.
        self._breakers = breakers
        # Phase 5 PR1: backend-api fetch helpers extracted into BackendClient.
        # Lazy import (like _tab_registry) to avoid load-time coupling; the
        # client holds a back-reference to this driver for transport + state.
        from .backend_client import BackendClient

        self._backend_client = BackendClient(self)
        # Phase 5 PR2: CDP wire primitives extracted into CDPTransport. Lazy
        # import for the same reason; the transport reaches through this driver
        # for _ws/_msg_id/_pending and calls back into reconnect() on socket death.
        from .cdp_transport import CDPTransport

        self._transport = CDPTransport(self)
        # Phase 5 PR3: ChatGPT composer DOM interaction extracted into
        # ChatGPTDom. Lazy import for the same reason; the DOM layer reaches
        # through this driver for _js/_cdp/_breakers and calls back into
        # navigate_new_chat() for the send-readiness path.
        from .chatgpt_dom import ChatGPTDom

        self._dom = ChatGPTDom(self)
        # Phase 5 PR4: streaming completion detection (Phase-1 appear loop +
        # Phase-2 stream loop) extracted into CompletionDetector. Lazy import
        # for the same reason; the detector reaches through this driver for
        # _js_strict, _fetch_end_turn_for_turn,
        # _get_live_conversation_id_best_effort, and reads _current_conv_id
        # (read-only — never assigned by the detector). It yields delta chunks
        # only; the terminal stop chunk and the _current_conv_id mutation stay
        # in send_and_stream.
        from .completion_detector import CompletionDetector

        self._completion = CompletionDetector(self)

    async def _attach_identity_listener(self) -> None:
        """A2: attach (or re-attach) the identity listener on the current ws.

        Called from ``connect()`` and ``reconnect()`` after the reader loop is
        running. The listener registers its ``Network.requestWillBeSent``
        handler on ``self._cdp_event_handlers`` and enables the Network domain
        for POST-body capture. Best-effort: a failure logs and leaves the
        listener unready — ``send_and_stream`` will fall back to dual-anchor
        correlation on the next send via the pre-send health check.
        """
        # Lazy import to avoid the module-load circular dependency
        # (identity_listener imports nothing from cdp_driver, but keeping
        # the pattern consistent with BackendClient/CompletionDetector).
        from .identity_listener import IdentityListener

        if self._identity_listener is None:
            self._identity_listener = IdentityListener(self)
        # Re-attach is idempotent: detach clears the old handler, attach
        # re-registers and re-enables Network on the new websocket.
        self._identity_listener.detach()
        try:
            await self._identity_listener.attach()
        except Exception as e:
            logger.warning("identity_listener_attach_failed (will degrade to dual-anchor): %s", e)

    async def connect(self) -> None:
        """Connect to Chrome's CDP and authenticate.

        Tab isolation: creates a dedicated chatgpt.com tab via Target.createTarget
        so this process owns its own DOM (no cross-process tab sharing). Falls back
        to the shared-tab discover-and-grab pattern if createTarget fails.

        If already connected (e.g. Service reconnects after login), reuses the
        existing owned tab instead of creating a new one.
        """
        # If we already own a tab from a prior connect attempt, reuse it
        if self._ws is not None:
            await self._ws.close()
            self._ws = None
        if self._reader_task and not self._reader_task.done():
            self._reader_task.cancel()
            try:
                await asyncio.wait_for(self._reader_task, timeout=2)
            except (TimeoutError, asyncio.CancelledError):
                pass
            self._reader_task = None

        # Resolve which tab to attach to, in priority order. The strategy is
        # governed by self.tab_mode:
        #
        #   "owned" (default, multi-session safe): each driver creates its own
        #     chatgpt.com tab via Target.createTarget. Two simultaneous drivers
        #     get two DOMs and cannot navigate each other's tab. Adoption is
        #     skipped unless _target_id is already set (reconnect/restart).
        #
        #   "adopt" (single-process compat): reuse an existing chatgpt.com tab
        #     when present (the pre-multi-session behavior). Cheaper on tab
        #     count, but two drivers adopting the same tab will contend on the
        #     shared DOM — only safe when you know there's a single driver.
        #
        #   1. Re-attach to a tab we already know about (_target_id set from a
        #      prior connect), whether we created it or adopted it. Both modes.
        #   2. owned mode → create a new owned tab.
        #      adopt mode → adopt an existing chatgpt.com tab, else create.
        #   3. Fallback (both modes): attach to any available page tab.
        ws_url = None
        if self._target_id:
            # Reuse the tab we already attached to on a prior connect attempt.
            ws_url = self._find_owned_tab_ws()
            if ws_url:
                logger.info("Reusing tab: %s", self._target_id)
        if not ws_url and self._existing_target:
            raise RuntimeError("The browser tab selected at sign-in is unavailable")
        if not ws_url and self.tab_mode == "adopt":
            # Single-process compat: try to adopt an existing chatgpt.com tab.
            ws_url = self._adopt_existing_chatgpt_tab()
        if not ws_url:
            # Registry reclaim (R3): before creating a new tab, check if THIS
            # instance owned a tab in a prior run that's still alive. Reclaim
            # is instance-scoped and lease-protected — never cross-session
            # adoption, never steals a live owner's tab. Skipped in adopt mode.
            if self._tab_registry:
                try:
                    live_ids = await self._live_target_ids()
                    reclaimed = self._tab_registry.reclaim(live_ids)
                    if reclaimed:
                        self._target_id = reclaimed
                        self._owns_target = True
                        ws_url = self._find_owned_tab_ws()
                        if ws_url:
                            logger.info(
                                "Reclaimed owned tab from registry: %s (instance %s)",
                                reclaimed,
                                self.instance_id,
                            )
                except Exception as e:
                    logger.debug("Tab registry reclaim failed (will create new): %s", e)
        if not ws_url:
            # Default path (owned mode) and adopt-mode fallback: create a new
            # dedicated tab so this driver owns its own DOM.
            try:
                ws_url = await self._create_owned_tab()
                logger.info("Connected via owned tab: %s", self._target_id)
                # Record the new tab in the registry so a restart can reclaim it.
                if self._tab_registry and self._target_id:
                    try:
                        self._tab_registry.record(self._target_id)
                    except Exception as e:
                        logger.debug("Tab registry record failed: %s", e)
            except OwnedTabRequiredError:
                # Never swallow the parallel-mode fail-closed signal — it must
                # propagate as REST 503 / MCP isError, not become a login wait.
                raise
            except Exception as e:
                if self._parallel_tabs:
                    # Parallel mode: refuse the shared-tab fallback. A fallback
                    # tab cannot be per-target locked, so silently adopting one
                    # would reintroduce the split-brain the bundle eliminates.
                    raise OwnedTabRequiredError(
                        f"Owned-tab creation failed in parallel mode; refusing "
                        f"shared-tab fallback: {e}"
                    ) from e
                if self.tab_mode == "owned":
                    # Owned mode: never adopt an arbitrary tab. The adopt
                    # fallback (_find_page_ws) picks ANY chatgpt.com tab,
                    # which could belong to another process — causing two
                    # drivers to race on the same tab. Fail closed with
                    # OwnedTabRequiredError (consistent with reconnect path)
                    # so callers have one stable failure contract.
                    # (ChatGPT design review, conv 6a507b4c + 6a526e19.)
                    raise OwnedTabRequiredError(
                        f"Owned-tab creation failed and shared-tab fallback "
                        f"is disabled in owned mode: {e}"
                    ) from e
                logger.warning("Tab isolation failed (%s) — falling back to shared tab", e)
                self._target_id = None
                self._owns_target = False
                ws_url = await self._find_page_ws()
        # Keepalive: ping every 20s, allow 10s for pong response. This is
        # the pre-A2 production value (set during parallel-tabs PR2); the A2
        # plan proposed ping_timeout=60, but the existing value of 10 passed
        # the post-idle survival test (130s idle, listener stayed alive) and
        # is tighter against transient stalls. Kept deliberately; see PR #39
        # review finding #4.
        self._ws = await websockets.connect(
            ws_url,
            max_size=100 * 1024 * 1024,
            ping_interval=20,
            ping_timeout=10,
        )
        self._reader_task = asyncio.create_task(self._reader_loop())
        logger.info("CDP connected to Chrome")
        # A2: attach the identity listener now that the reader loop is running.
        # Persistent from connect — re-attached on reconnect. The listener
        # registers its Network.requestWillBeSent handler on the dispatch
        # table (Step 1) and enables the Network domain for POST-body capture.
        await self._attach_identity_listener()
        if self.has_owned_target:
            await self._console_diagnostics.attach()
        # Wait for the freshly-grabbed tab to actually be on chatgpt.com before
        # fetching the token — see _wait_for_chatgpt_ready. Without this the
        # fetch races the page load and returns an empty accessToken, killing
        # the MCP process on startup. Best-effort: a False return falls through
        # to _refresh_token, which has its own retry loop as a safety net.
        phase=time.monotonic()
        if self._owned_ui_prepare is not None:
            await self._owned_ui_prepare(self)
        else:
            await self._wait_for_chatgpt_ready()
        logger.info("BROWSER_PHASE target=%s stage=composer_ready elapsed_ms=%.3f",self._target_id,(time.monotonic()-phase)*1000)
        phase=time.monotonic()
        await self._refresh_token()
        logger.info("BROWSER_PHASE target=%s stage=auth_ready elapsed_ms=%.3f",self._target_id,(time.monotonic()-phase)*1000)
        # Establish the send-readiness invariant before connect() returns: a
        # connected driver must be able to type a message. connect() may have
        # attached to a chatgpt.com/ home/landing tab (or adopted an arbitrary
        # existing tab) that is auth-valid but lacks the composer — without
        # this, the next type_message raises "No composer found" and surfaces
        # as an opaque 500. Done AFTER auth so we never navigate on an
        # unauthenticated page. Best-effort: a failure logs and falls through
        # (send_and_stream has its own defensive check); it does not abort
        # startup, since reads (list_models etc.) work without a composer.
        if self._owned_ui_prepare is None:
            try:
                await self._ensure_send_ready()
            except Exception as e:
                logger.warning(
                    "connect(): send-readiness not established (%s) — reads still "
                    "work; sends will fail until the tab reaches a chat page",
                    e,
                )
        # Start the heartbeat lease for our owned tab (R3), so a long
        # generation (60-90s) doesn't let the lease expire and let another
        # process reclaim our tab mid-stream. Background task, cancelled in
        # close(). Also opportunistically heartbeats on send/connect.
        self._start_heartbeat()

    def _start_heartbeat(self) -> None:
        """Start the background heartbeat task for the owned-tab lease."""
        if self._heartbeat_task and not self._heartbeat_task.done():
            return
        if not self._tab_registry:
            return
        self._heartbeat_task = asyncio.create_task(self._heartbeat_loop())

    async def _heartbeat_loop(self) -> None:
        """Refresh this instance's tab lease every HEARTBEAT_INTERVAL_SECONDS.

        Runs for the driver's lifetime so a 90s generation can't expire the
        60s TTL. Self-healing: a single heartbeat exception is logged and the
        loop continues — if the task died, the lease would expire and another
        process could reclaim our tab mid-session (ensure_current_conversation
        guards wrong-conversation sends, but not the tab being closed/reused).
        Only CancelledError (close/shutdown) stops the loop.
        """
        from .tab_registry import HEARTBEAT_INTERVAL_SECONDS

        try:
            while True:
                try:
                    await asyncio.sleep(HEARTBEAT_INTERVAL_SECONDS)
                    self._tab_registry.heartbeat(self._target_id)
                except asyncio.CancelledError:
                    raise  # shutdown — let it propagate
                except Exception as e:
                    logger.warning("Heartbeat failed (will retry): %s", e)
        except asyncio.CancelledError:
            pass

    async def _live_target_ids(self) -> set[str]:
        """Return the set of currently-live page target IDs from /json/list."""
        import urllib.request

        try:
            loop = asyncio.get_event_loop()

            def _fetch():
                with urllib.request.urlopen(
                    f"http://localhost:{self.port}/json", timeout=5
                ) as resp:
                    import json as _json

                    targets = _json.loads(resp.read())
                return {t.get("id") for t in targets if t.get("type") == "page"}

            return await loop.run_in_executor(None, _fetch)
        except Exception:
            return set()

    def tab_status(self) -> dict:
        """Snapshot of this driver's tab/session state (R6 observability).

        Surfaced for logging at connect() and available for /health or
        debugging. Includes the registry entry (instance_id, target_id,
        heartbeat age) plus the live driver state (tab_mode, owns_target,
        current conversation).
        """
        status = {
            "tab_mode": self.tab_mode,
            "target_id": self._target_id,
            "owns_target": self._owns_target,
            "instance_id": self.instance_id,
            "conv_id": self._current_conv_id,
        }
        if self._tab_registry:
            status["registry"] = self._tab_registry.status()
        return status

    async def reconnect(self) -> None:
        """Reconnect after a socket drop (#4).

        Re-discovers the page websocket URL (Chrome may have restarted with a
        different one), re-opens the connection, and restarts the background
        reader. Resets stale state (#18): _current_conv_id and _current_model
        are cleared because a socket death almost certainly means the page
        navigated or the tab was closed — the old conversation/model context
        is no longer valid.

        Backoff: 3 attempts at 2s/5s/10s before giving up.
        """
        # Stop the old reader if it's still running
        if self._reader_task and not self._reader_task.done():
            self._reader_task.cancel()
            try:
                await asyncio.wait_for(self._reader_task, timeout=2)
            except (TimeoutError, asyncio.CancelledError):
                pass
        self._reader_task = None
        # Close the dead socket if present
        if self._ws:
            try:
                await self._ws.close()
            except Exception:
                pass
            self._ws = None
        # Clear stale state (#18) — the page we reconnect to may be different
        self._current_conv_id = None
        # PR4: capture the pre-reconnect target so we can detect a target change
        # (drift) after a successful reconnect in parallel mode.
        _pre_reconnect_target_id = self._target_id
        self._current_model = None
        self._pending.clear()

        # Reconnect with backoff
        for attempt, delay in enumerate([2, 5, 10], 1):
            try:
                ws_url = None
                # Reuse priority mirrors connect(): re-attach to a known
                # _target_id (both modes), then honor tab_mode for the
                # create-vs-adopt decision.
                if self._target_id:
                    ws_url = self._find_owned_tab_ws()
                    if ws_url:
                        logger.info("Re-finding tab: %s", self._target_id)
                if not ws_url and self.tab_mode == "adopt":
                    ws_url = self._adopt_existing_chatgpt_tab()
                if not ws_url and self._owned_ui_prepare is not None:
                    # Pool workers must never replace a target underneath an
                    # in-flight lease; the pool verifies cleanup and replaces it.
                    raise OwnedTabRequiredError("Owned worker target disappeared")
                if not ws_url:
                    logger.info("No reusable tab — creating new one")
                    try:
                        ws_url = await self._create_owned_tab()
                    except Exception as create_err:
                        if self._parallel_tabs:
                            # Ownership-invariant violation: parallel mode
                            # cannot fall back to a shared tab. Raise inside
                            # the try so the OwnedTabRequiredError escape
                            # (not the broad retry) handles it.
                            raise OwnedTabRequiredError(
                                f"Reconnect owned-tab creation failed in "
                                f"parallel mode; refusing fallback: {create_err}"
                            ) from create_err
                        if self.tab_mode == "owned":
                            # Owned mode: tab creation failed and we must not
                            # fall back to adopting an arbitrary tab. Raise
                            # OwnedTabRequiredError so the reconnect retry
                            # loop doesn't swallow it.
                            raise OwnedTabRequiredError(
                                f"Reconnect owned-tab creation failed and "
                                f"shared-tab fallback is disabled in owned "
                                f"mode: {create_err}"
                            ) from create_err
                        raise
                if not ws_url:
                    if self._parallel_tabs:
                        # Parallel mode: no shared-tab fallback (split-brain guard).
                        raise OwnedTabRequiredError(
                            "Reconnect could not obtain an owned tab; refusing "
                            "shared-tab fallback in parallel mode"
                        )
                    if self.tab_mode == "owned":
                        # Owned mode: never adopt an arbitrary tab on reconnect.
                        # The adopt fallback could steal another process's tab,
                        # causing two drivers to race on the same DOM. Fail
                        # closed — raise OwnedTabRequiredError so the reconnect
                        # retry loop doesn't swallow it (it's in the immediate-
                        # raise list at line 802).
                        raise OwnedTabRequiredError(
                            "Reconnect could not obtain an owned tab and "
                            "shared-tab fallback is disabled in owned mode"
                        )
                    ws_url = await self._find_page_ws()
                self._ws = await websockets.connect(
                    ws_url,
                    max_size=100 * 1024 * 1024,
                    ping_interval=20,
                    ping_timeout=10,
                )
                self._reader_task = asyncio.create_task(self._reader_loop())
                # Same settle wait as connect() — the reconnected tab (re-found
                # or re-created) may have just navigated. See _wait_for_chatgpt_ready.
                await self._wait_for_chatgpt_ready()
                await self._refresh_token()
                logger.info("CDP reconnected on attempt %d", attempt)
                # A2: re-attach the identity listener on the new websocket.
                await self._attach_identity_listener()
                if self.has_owned_target:
                    await self._console_diagnostics.attach()
                # Success: clear CDP failure history and recover a half-open
                # breaker. Only after refresh_token succeeds — a reconnect that
                # reopens the socket but can't auth isn't a clean recovery.
                if self._breakers:
                    self._breakers.record_success(BreakerKind.CDP_RECONNECT)
                # PR4 drift guard: raise if the owned target changed during
                # reconnect (parallel mode only). See _assert_reconnect_target_stable.
                self._assert_reconnect_target_stable(_pre_reconnect_target_id)
                return
            except OwnedTabRequiredError:
                # Never let the parallel-mode fail-closed signal be swallowed by
                # the reconnect retry loop / CDPReconnectError wrapping below.
                raise
            except Exception as e:
                # Transient WS/auth/CDP errors still retry (parallel mode does
                # NOT change retry policy for same-target reconnect failures —
                # only ownership-invariant violations raise OwnedTabRequiredError
                # inside the try, above).
                logger.warning("Reconnect attempt %d failed: %s", attempt, e)
                if attempt < 3:
                    await asyncio.sleep(delay)
        if self._breakers:
            self._breakers.record_failure(BreakerKind.CDP_RECONNECT)
        raise CDPReconnectError("CDP reconnect failed after 3 attempts")

    async def _find_page_ws(self) -> str:
        """Find a suitable page's websocket URL."""
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/json/list")
        with urllib.request.urlopen(req, timeout=5) as resp:
            targets = json.loads(resp.read())

        pages = [t for t in targets if t.get("type") == "page"]
        if not pages:
            raise RuntimeError("No browser pages found — is Chrome running with chatgpt.com?")

        # Prefer chatgpt.com page
        chatgpt = [
            t
            for t in pages
            if "chatgpt.com" in t.get("url", "") or "chatgpt.com" in t.get("title", "")
        ]
        candidates = chatgpt if chatgpt else pages

        # #16: liveness check — skip targets whose WS URL is unreachable
        # (crashed tab, about:blank after recovery, etc.)
        for target in candidates:
            ws_url = target.get("webSocketDebuggerUrl")
            if not ws_url:
                continue
            try:
                # Quick HTTP check that the page target is alive
                check_url = f"http://127.0.0.1:{self.port}/json"
                with urllib.request.urlopen(
                    urllib.request.Request(check_url), timeout=3
                ) as check_resp:
                    _alive = json.loads(check_resp.read())
                # If we can reach /json and the target has a WS URL, it's alive
                logger.info("Using page: %s", target.get("title", "")[:60])
                return ws_url
            except Exception:
                logger.debug("Target not alive: %s", target.get("title", "")[:40])
                continue
        # Fallback: return the first candidate even if liveness check failed
        target = candidates[0]
        logger.info("Using page (fallback): %s", target.get("title", "")[:60])
        return target["webSocketDebuggerUrl"]

    async def _browser_cdp(self, method: str, params: dict = None, timeout: float = 10) -> dict:
        """Reuse the local browser websocket; never replay an uncertain command."""
        from .browser_cdp_connection import BrowserCDPConnection
        if not hasattr(self, "_browser_connection"):
            self._browser_connection = BrowserCDPConnection(self.port)
        return await self._browser_connection.command(method, params, timeout)

    async def _create_owned_tab(self) -> str:
        """Create a new chatgpt.com tab and return its page WS URL.

        Calls Target.createTarget via the browser WS, stores the targetId,
        then looks up the new tab's webSocketDebuggerUrl via /json/list.
        Returns the page WS URL. Sets self._target_id.
        """
        params = {"url": self._owned_home}
        if self._owned_background:
            params["background"] = True
        resp = await self._browser_cdp("Target.createTarget", params)
        if "error" in resp:
            raise RuntimeError(f"Target.createTarget failed: {resp['error']}")
        self._target_id = resp.get("result", {}).get("targetId")
        if not self._target_id:
            raise RuntimeError("Target.createTarget returned no targetId")
        self._owns_target = True  # we created it → close() will tear it down
        logger.info("Created owned tab: %s", self._target_id)
        # Wait for the tab to appear in /json/list, then get its WS URL
        for _ in range(20):
            targets = json.loads(
                urllib.request.urlopen(
                    urllib.request.Request(f"http://127.0.0.1:{self.port}/json/list"),
                    timeout=5,
                ).read()
            )
            for t in targets:
                if t.get("id") == self._target_id:
                    ws_url = t.get("webSocketDebuggerUrl")
                    if ws_url:
                        logger.info("Owned tab WS: %s", ws_url[:80])
                        return ws_url
            await asyncio.sleep(0.5)
        raise RuntimeError(f"Created tab {self._target_id} but couldn't find its WS URL")

    def _find_owned_tab_ws(self) -> str | None:
        """Look up an owned tab's WS URL from /json/list. Returns None if gone."""
        try:
            targets = json.loads(
                urllib.request.urlopen(
                    urllib.request.Request(f"http://127.0.0.1:{self.port}/json/list"),
                    timeout=5,
                ).read()
            )
            for t in targets:
                if t.get("id") == self._target_id:
                    return t.get("webSocketDebuggerUrl")
        except Exception:
            pass
        return None

    def _adopt_existing_chatgpt_tab(self) -> str | None:
        """Find an existing chatgpt.com tab in /json/list to adopt.

        ``Target.createTarget`` always opens a new tab, but at startup Chrome
        is typically already on chatgpt.com (the launch URL) and/or a prior
        service run left an owned tab behind. Reusing one of those instead of
        creating yet another keeps the tab count stable across restarts.

        Adopts (in priority order):
          1. A tab we previously owned (id == self._target_id).
          2. The first chatgpt.com page target with a live WS URL.

        Returns the WS URL and sets self._target_id / self._owns_target on a
        hit; returns None when no suitable tab exists (caller should create
        one). Never raises — a /json/list failure collapses to None.
        """
        try:
            targets = json.loads(
                urllib.request.urlopen(
                    urllib.request.Request(f"http://127.0.0.1:{self.port}/json/list"),
                    timeout=5,
                ).read()
            )
        except Exception:
            return None

        # 1. A previously-owned tab we can re-attach to.
        if self._target_id:
            for t in targets:
                if t.get("id") == self._target_id:
                    ws_url = t.get("webSocketDebuggerUrl")
                    if ws_url:
                        # Ownership state is preserved — _owns_target unchanged.
                        return ws_url

        # 2. Any existing chatgpt.com page tab. Adopting it flips ownership to
        #    False so close() will NOT close it (it's not ours to close).
        for t in targets:
            if t.get("type") != "page":
                continue
            url = t.get("url", "")
            title = t.get("title", "")
            if "chatgpt.com" not in url and "chatgpt.com" not in title:
                continue
            ws_url = t.get("webSocketDebuggerUrl")
            if not ws_url:
                continue
            self._target_id = t.get("id")
            self._owns_target = False
            logger.info(
                "Adopted existing chatgpt.com tab: %s (will not close on shutdown)",
                self._target_id,
            )
            return ws_url

        return None

    async def _wait_for_chatgpt_ready(self) -> bool:
        """Wait for the connected tab to actually be on chatgpt.com.

        ``connect``/``reconnect`` grab a page websocket whose target exists
        milliseconds after ``Target.createTarget`` — before the page has
        navigated to chatgpt.com. A relative ``fetch('/api/auth/session')``
        fired against that cold tab resolves against the wrong origin (e.g.
        ``about:blank``) and returns an empty accessToken, tripping the auth
        gate and killing the MCP process on startup.

        Polls until ``location.href`` is on chatgpt.com AND ``readyState`` is
        past 'loading'. The token fetch only needs the page to be on the right
        origin with cookies attached — the full SPA (#prompt-textarea) is not
        required, so this is lighter than the ``navigate_*`` readiness checks.

        Mirrors ``_wait_for_login`` (conftest.py): uses the soft ``_js``
        evaluator so a transient CDP error collapses to '' instead of aborting,
        and never raises — a False return falls through to ``_refresh_token``,
        whose own retry loop is the safety net.

        Returns True if ready within the deadline, False on timeout.
        """
        from .dom_wait import wait_dom
        if await wait_dom(self,
                "()=>location.origin==='https://chatgpt.com'&&document.readyState!=='loading'",
                timeout=_CONNECT_READY_TIMEOUT):
            return True
        logger.warning(
            "Owned tab did not report chatgpt.com ready within %ds — "
            "proceeding (token refresh will retry)",
            _CONNECT_READY_TIMEOUT,
        )
        return False

    async def _refresh_token(self) -> None:
        """Get a fresh access token from /api/auth/session, with retry.

        Delegated to BackendClient (Phase 5 PR1 extraction). Kept as a thin
        delegator so callers, reconnect/connect paths, and test stubs that
        patch ``driver._refresh_token`` keep working unchanged.
        """
        await self._backend_client._refresh_token()

    # ── CDP primitives ────────────────────────────────────────

    async def _reader_loop(self) -> None:
        """Background reader: sole consumer of self._ws.recv().

        Delegated to CDPTransport (Phase 5 PR2 extraction). Preserved exactly:
        sole ``_ws.recv()`` consumer, routes responses to ``_pending`` by id,
        fails all pending futures on socket close.
        """
        await self._transport._reader_loop()

    async def _cdp(
        self, method: str, params: dict = None, timeout: float = 15, _retry: bool = True
    ) -> dict:
        """Send a CDP command and await its response.

        Delegated to CDPTransport (Phase 5 PR2 extraction). Preserved exactly:
        id-keyed future routing, one reconnect-and-retry through
        ``self.reconnect()`` on socket death (Layer-2 breaker semantics stay
        there), ``_retry`` recursion guard.
        """
        return await self._transport._cdp(method, params, timeout, _retry)

    @staticmethod
    def _should_reconnect(exc: Exception) -> bool:
        """True for socket-death signatures; False otherwise.

        Delegated to CDPTransport (Phase 5 PR2 extraction). Pure classifier,
        no state."""
        from .cdp_transport import CDPTransport

        return CDPTransport._should_reconnect(exc)

    async def _js(self, expr: str, timeout: float = 15) -> str:
        """Soft ``Runtime.evaluate`` — returns "" on failure.

        Delegated to CDPTransport (Phase 5 PR2 extraction)."""
        return await self._transport._js(expr, timeout)

    async def _js_with_data(self, expr_template: str, data: dict, timeout: float = 15) -> str:
        """Evaluate JS with safely injected ``__D`` data variables (soft).

        Delegated to CDPTransport (Phase 5 PR2 extraction)."""
        return await self._transport._js_with_data(expr_template, data, timeout)

    async def _js_strict(self, expr: str, timeout: float = 15) -> str:
        """Strict ``Runtime.evaluate`` — raises CDPJSError on failure.

        Delegated to CDPTransport (Phase 5 PR2 extraction)."""
        return await self._transport._js_strict(expr, timeout)

    async def _js_with_data_strict(
        self, expr_template: str, data: dict, timeout: float = 15
    ) -> str:
        """Strict variant of _js_with_data — raises CDPJSError on failure.

        Delegated to CDPTransport (Phase 5 PR2 extraction)."""
        return await self._transport._js_with_data_strict(expr_template, data, timeout)

    # ── Model Selection ───────────────────────────────────────

    async def select_model(self, slug: str) -> bool:
        """Select a model in the ChatGPT model picker.

        Clicks the model picker button, waits for the dropdown,
        finds the item matching *slug*, and clicks it.

        Returns True if the model was selected, False if it failed
        (e.g. model not found, picker not available).  Failures are
        non-fatal — the request proceeds with whatever model is active.
        """
        if slug in ("auto", None, ""):
            return True  # auto is the default, no action needed

        # Track the current model
        self._current_model = slug

        # Click the model picker button
        picker_clicked = await self._js(
            "(function() {"
            "  var btn = document.querySelector('#model-selector-btn') "
            "    || document.querySelector('button[aria-label*=\"Model\"]') "
            "    || document.querySelector('[data-testid*=\"model\"]') "
            "    || document.querySelector('button[class*=\"model\"]');"
            "  if (!btn) return 'no picker';"
            "  btn.click();"
            "  return 'clicked';"
            "})()"
        )
        if picker_clicked != "clicked":
            logger.warning(
                "Model picker not found: %s — proceeding with active model", picker_clicked
            )
            return False

        # Wait for dropdown to appear
        await asyncio.sleep(0.8)

        # Find and click the target model item
        # The dropdown renders model items as buttons or list items with the slug
        result = await self._js_with_data(
            "(function() {"
            "  var items = document.querySelectorAll("
            '    \'button[data-testid*="model"], '
            '    \'[class*="model-item"], '
            '    \'[class*="modelOption"], '
            '    \'li[class*="model"], '
            "    'div[class*=\"model\"] button'"
            "  );"
            "  for (var i = 0; i < items.length; i++) {"
            "    var el = items[i];"
            "    var text = (el.textContent || '').toLowerCase();"
            "    var dataSlug = (el.getAttribute('data-slug') || '').toLowerCase();"
            "    if (dataSlug === __D.slug || text.indexOf(__D.slug) !== -1) {"
            "      el.click();"
            "      return 'selected';"
            "    }"
            "  }"
            "  // Fallback: try broader search in the dropdown"
            "  var allBtns = document.querySelectorAll('button, [role=\"menuitem\"]');"
            "  for (var j = 0; j < allBtns.length; j++) {"
            "    var t = (allBtns[j].textContent || '').toLowerCase();"
            "    if (t.indexOf(__D.slug) !== -1) {"
            "      allBtns[j].click();"
            "      return 'selected-fallback';"
            "    }"
            "  }"
            "  return 'not-found';"
            "})()",
            {"slug": slug.lower()},
        )

        if result in ("selected", "selected-fallback"):
            logger.info("Model selected: %s (%s)", slug, result)
            await asyncio.sleep(0.5)  # Let UI settle
            return True

        # #8: Close the dropdown if model wasn't found, so it doesn't
        # overlay the textarea and corrupt subsequent type/send operations.
        if result == "not-found":
            try:
                await self._js_strict("document.body.click()")  # dismiss dropdown
            except Exception:
                pass  # best-effort
        logger.warning(
            "Model '%s' not found in picker: %s — proceeding with active model", slug, result
        )
        return False

    # ── Navigation ────────────────────────────────────────────

    async def navigate_new_chat(self, gizmo_id: str = None, *, temporary: bool = False, force_full: bool = False, maintenance: bool = False) -> None:
        """Navigate to a fresh chat. Optionally scope to a project gizmo."""
        import os
        from .draft_recovery import (enabled as draft_recovery_enabled, draft_probe,
                                     recover_plain_draft, inspect_fresh_or_draft)
        from .kestrel import measure_phase, mark_label
        recover_draft = not gizmo_id and draft_recovery_enabled()
        if recover_draft and not force_full:
            lease = getattr(self, "_foreground_lease", None)
            identity_check = getattr(lease, "assert_identity", None)
            if identity_check is not None:
                identity_check()
            # Combine the archive eligibility and blank-view checks. A clean
            # warm view avoids both the extra draft probe and SPA navigation.
            if not temporary and os.getenv("W2A_SPA_NAVIGATION", "1") == "1":
                with measure_phase("fresh_view_probe_ms"):
                    state = await inspect_fresh_or_draft(self, False)
                if identity_check is not None:
                    identity_check()
                if state is not None and state["blank"] is True:
                    self._current_conv_id = None
                    mark_label("fresh_view_path", "verified_blank")
                    return
            else:
                state = None
            with measure_phase("draft_recovery_ms"):
                recovered = (await recover_plain_draft(self, temporary, identity_check=identity_check) if state is None
                             else await recover_plain_draft(self, temporary, snapshot=state.get("draft"),
                                                            identity_check=identity_check))
            if recovered:
                # The editor may briefly re-render after deleting a draft.
                # Preserve all live identity, focus and account checks.
                verify = getattr(lease, "verify", None)
                if verify is not None:
                    from .model_modes import ModeUnavailable
                    deadline = time.monotonic() + 8
                    while True:
                        try:
                            await verify()
                            break
                        except ModeUnavailable:
                            if identity_check is not None:
                                identity_check()
                            if time.monotonic() >= deadline:
                                raise
                            await asyncio.sleep(.2)
                self._current_conv_id = None
                mark_label("fresh_view_path", "draft_recovered")
                return
        if not force_full and not gizmo_id and os.getenv("W2A_SPA_NAVIGATION", "1") == "1":
            from .spa_navigation import navigate_fresh
            if await navigate_fresh(self, temporary):
                return
            logger.info("SPA fresh navigation did not verify; using full navigation")
        if temporary:
            url = "https://chatgpt.com/?temporary-chat=true"
        elif gizmo_id:
            url = f"https://chatgpt.com/g/{gizmo_id}/project"
        else:
            if not maintenance and self._existing_target and await self._blank_chat_ready():
                self._current_conv_id = None
                return
            # The bare ``chatgpt.com/`` home shell renders only the hidden
            # fallback textarea (``name=prompt-textarea``, no id, not visible),
            # so neither COMPOSER_SELECTOR nor COMPOSER_FALLBACK_SELECTOR matches
            # and type_message fails with "No composer found". The
            # ``?model=auto`` query triggers the SPA to render the real
            # ProseMirror composer reliably. Verified live: bare home → no
            # composer after 20s; ``?model=auto`` → composer present.
            url = "https://chatgpt.com/?model=auto"
        if gizmo_id and not temporary:
            await self._navigate_scoped_page(url)
            self._current_conv_id = None
            return
        from .dom_wait import wait_dom
        from urllib.parse import urlsplit, parse_qs

        logger.info("Navigate: %s", url)
        started = time.monotonic()
        old_document = await self._js_strict("performance.timeOrigin")
        nav = await self._cdp("Page.navigate", {"url": url}, _retry=False)
        if "error" in nav or nav.get("result", {}).get("errorText"):
            raise RuntimeError("Browser navigation failed")
        target = urlsplit(url)
        temporary_query = parse_qs(target.query).get("temporary-chat") == ["true"]
        # Never accept an editor left over from the preceding document.
        # Keep the existing origin and temporary-mode guards.
        data = json.dumps({
            "origin": f"{target.scheme}://{target.netloc}",
            "path": target.path or "/",
            "temporary": temporary_query,
            "oldDocument": old_document,
        })
        predicate = (
            "(() => {const cfg=" + data + ";"
            "const u=new URL(location.href);"
            "if(u.origin!==cfg.origin || u.pathname!==cfg.path || "
            "performance.timeOrigin===cfg.oldDocument || "
            "(u.searchParams.get('temporary-chat')==='true')!==cfg.temporary) return false;"
            f"const editor={visible_editor(json.dumps(COMPOSER_SELECTOR + ', ' + COMPOSER_FALLBACK_SELECTOR))};"
            "return !!editor && !editor.matches(':disabled,[aria-disabled=true],[readonly]') "
            "&& (editor.isContentEditable || editor.tagName==='TEXTAREA') "
            "&& !(editor.value || editor.textContent || '').trim() "
            "&& !document.querySelector('[data-message-author-role=user]');})"
        )
        if maintenance:
            # The old document and every old turn must be gone. A
            # coalesced observer lowers renderer work during hydration.
            from .spa_navigation import blank_predicate
            strict=blank_predicate(temporary,None)
            predicate=("()=>performance.timeOrigin!=="+json.dumps(old_document)
                       +"&&("+strict+")()")
        if recover_draft:
            candidate = draft_probe(temporary)
            ready_or_draft = (
                "()=>(" + predicate + ")() || "
                "(performance.timeOrigin!==" + json.dumps(old_document) + " && !!(" + candidate + ")())"
            )
            if not await wait_dom(self, ready_or_draft, timeout=30, **({"coalesce":True} if maintenance else {})):
                await self._raise_page_blocker()
                raise RuntimeError("Timed out waiting for a fresh chat composer")
            if await self._js_strict("(" + predicate + ")()", timeout=3) is not True:
                if not await recover_plain_draft(self, temporary,identity_check=getattr(getattr(self,"_foreground_lease",None),"assert_identity",None)):
                    raise RuntimeError("Fresh composer contains a draft that could not be safely recovered")
                if await self._js_strict("(" + predicate + ")()", timeout=3) is not True:
                    raise RuntimeError("Fresh composer did not verify after draft recovery")
        elif not await wait_dom(self, predicate, timeout=30, **({"coalesce":True} if maintenance else {})):
            await self._raise_page_blocker()
            raise RuntimeError("Timed out waiting for a fresh chat composer")
        if temporary and not await self.on_temporary_page():
            raise RuntimeError("Temporary chat URL could not be confirmed")
        logger.info("Navigation ready in %.3fs", time.monotonic()-started)
        self._current_conv_id = None

    async def _blank_chat_ready(self) -> bool:
        editor = json.dumps(COMPOSER_SELECTOR + ", " + COMPOSER_FALLBACK_SELECTOR)
        return await self._js(
            "(function() {"
            "  const url = new URL(location.href);"
            f"  const editor = {visible_editor(editor)};"
            "  return url.origin === 'https://chatgpt.com' && url.pathname === '/'"
            "      && !url.searchParams.has('temporary-chat')"
            "      && !!editor && !!editor.getClientRects().length"
            "      && !(editor.value || editor.textContent || '').trim()"
            "      && !document.querySelector('[data-message-author-role=user]');"
            "})()"
        ) is True

    async def on_temporary_page(self) -> bool:
        return await self._js_strict(
            "location.origin === 'https://chatgpt.com' && "
            "new URL(location.href).searchParams.get('temporary-chat') === 'true'"
        ) is True

    async def _has_composer(self) -> bool:
        """Is a send-capable composer present on the live tab?

        Delegated to ChatGPTDom (Phase 5 PR3 extraction)."""
        return await self._dom._has_composer()

    async def _ensure_send_ready(self) -> None:
        """Guarantee the live tab can accept a typed message.

        Delegated to ChatGPTDom (Phase 5 PR3 extraction). Preserved exactly:
        poll-then-navigate-via-``navigate_new_chat``, COMPOSER_SEND_READINESS
        breaker record_failure on persistent failure (registry stays on driver).
        """
        await self._dom._ensure_send_ready()

    async def _wait_for_composer(self, timeout: float = 8) -> bool:
        """Poll until a composer appears, or *timeout* seconds elapse.

        Delegated to ChatGPTDom (Phase 5 PR3 extraction)."""
        return await self._dom._wait_for_composer(timeout)

    @staticmethod
    def _conversation_readiness_probe(conversation_id, old_document=None):
        """Read only readiness flags; do not collect conversation contents."""
        target = json.dumps(conversation_id)
        editor = visible_editor(json.dumps(COMPOSER_SELECTOR + ", " + COMPOSER_FALLBACK_SELECTOR))
        return (
            "()=>{const u=new URL(location.href);"
            f"const parts=u.pathname.split('/').filter(Boolean), e={editor};"
            "const visible=x=>!!x.getClientRects().length&&getComputedStyle(x).visibility==='visible';"
            f"const route=u.origin==='https://chatgpt.com'&&parts.some((x,i)=>x==='c'&&parts[i+1]==={target});"
            "const turns=[...document.querySelectorAll('[data-message-author-role=user],[data-message-author-role=assistant],[data-turn-key]')];"
            "return {route,document_ready:document.readyState!=='loading',"
            "page_visible:document.visibilityState==='visible',focused:document.hasFocus(),"
            "ready_state:document.readyState,"
            "login_visible:[...document.querySelectorAll('a[href*=\"/auth/login\"],button[data-testid=login-button]')].some(visible),"
            "draft_present:[...document.querySelectorAll(" + json.dumps(COMPOSER_SELECTOR + ", " + COMPOSER_FALLBACK_SELECTOR) + ")].filter(visible).some(x=>(x.isContentEditable||x.tagName==='TEXTAREA')&&!!(x.tagName==='TEXTAREA'?x.value:x.textContent||'').trim()),"
            "hidden_composer_text:[...document.querySelectorAll(" + json.dumps(COMPOSER_SELECTOR + ", " + COMPOSER_FALLBACK_SELECTOR) + ")].some(x=>!visible(x)&&!!(x.value||x.textContent||'').trim()),"
            f"document_changed:{'true' if old_document is None else 'performance.timeOrigin!=='+json.dumps(old_document)},"
            "editor_present:!!e,editor_editable:!!e&&(e.isContentEditable||e.tagName==='TEXTAREA')&&!e.matches(':disabled,[aria-disabled=true],[readonly]'),"
            "editor_empty:!!e&&!(e.tagName==='TEXTAREA'?e.value:e.textContent||'').trim(),"
            "history_visible:turns.some(x=>visible(x)&&!!x.innerText.trim()),"
            "idle:!document.querySelector('[data-testid=stop-button]'),"
            "signed_in:!!document.querySelector('button[aria-label=\"Select ChatGPT model\"]'),"
            "no_challenge:!document.querySelector('#challenge-form,#cf-challenge-running,iframe[src*=\"challenges.cloudflare.com\"]')};}"
        )

    async def navigate_conversation(self, conversation_id: str) -> None:
        """Verify the requested chat; at most one safe pre-send cold reload."""
        from .navigation_watch import NavigationWatch
        from .model_modes import ID_RE
        if not isinstance(conversation_id,str) or not ID_RE.fullmatch(conversation_id):
            raise ValueError("Invalid conversation ID")
        watch=NavigationWatch(self,conversation_id)
        self._navigation_watch=watch
        try:
            await CDPDriver._navigate_conversation_verified(self,conversation_id,watch)
        finally:
            watch.close()
            if self._navigation_watch is watch:self._navigation_watch=None

    async def _navigate_conversation_verified(self, conversation_id, watch):
        from .dom_wait import wait_dom
        from .model_modes import ID_RE
        from .kestrel import active_trace,audit_event
        import os
        if not isinstance(conversation_id,str) or not ID_RE.fullmatch(conversation_id):
            raise ValueError("Invalid conversation ID")
        started=time.monotonic()
        # Let saved history hydrate on the requested route before a safe
        # reload. Reloading after only 12s can discard an ongoing hydration.
        # The enclosing navigation stage is bounded at 55 seconds.
        deadline=started+50
        self._current_conv_id=None
        target,socket=self.target_id,self._ws
        required=("route","document_ready","document_changed","editor_present","editor_editable",
                  "editor_empty","history_visible","idle","signed_in","no_challenge")
        observed=required+("page_visible","focused","login_visible","draft_present","hidden_composer_text")
        attempt=0
        def report(phase,state=None,**extra):
            flags={k:state.get(k) if isinstance(state,dict) and type(state.get(k)) is bool else None for k in observed}
            ready_state=state.get("ready_state") if isinstance(state,dict) else None
            if ready_state not in ("loading","interactive","complete"):ready_state=None
            audit_event("navigation_guard",phase=phase,attempt=attempt,
                        elapsed_ms=round((time.monotonic()-started)*1000,3),
                        flags=flags,ready_state=ready_state,**extra)
        def remaining(cap):
            left=deadline-time.monotonic()
            if left<=0:raise RuntimeError("Conversation readiness deadline exceeded")
            return min(cap,left)
        def identity():
            watch.check()
            if self.target_id!=target or self._ws is not socket:
                raise RuntimeError("Navigation target or transport changed")
        async def read(probe,cap=3):
            identity()
            state=await self._js_strict("("+probe+")()",timeout=remaining(cap))
            identity()
            return state
        def ready(state):
            return isinstance(state,dict) and all(state.get(k) is True for k in required)
        async def navigate():
            identity()
            old=await self._js_strict("performance.timeOrigin",timeout=remaining(3))
            if type(old) not in (int,float):
                raise RuntimeError("Navigation document identity unavailable")
            identity()
            watch.arm()
            nav=await self._cdp("Page.navigate",{"url":"https://chatgpt.com/c/"+conversation_id},
                                timeout=remaining(4),_retry=False)
            identity()
            if "error" in nav or nav.get("result",{}).get("errorText"):
                raise RuntimeError("Browser navigation failed")
            return self._conversation_readiness_probe(conversation_id,old)
        probe=self._conversation_readiness_probe(conversation_id)
        state=await read(probe,5)
        reuse=isinstance(state,dict) and state.get("route") is True
        report("initial",state,reused=reuse)
        guard_enabled=os.getenv("KESTREL_NAVIGATION_GUARD","1")=="1"
        initial_lease=getattr(self,"_foreground_lease",None)
        cold_retry=(guard_enabled and not reuse and self.has_owned_target is True
                    and initial_lease is not None and getattr(initial_lease,"released",True) is False)
        # No reload if the same chat already existed: preserve any drafts
        # or running turn. An unrelated old page with a known draft or busy
        # generation must not be navigated either.
        if not reuse:
            if isinstance(state,dict) and (state.get("draft_present") is True or state.get("idle") is False
                    or state.get("login_visible") is True or state.get("no_challenge") is False):
                report("rejected",state,reason="unsafe_current_page",retry=False)
                await self._raise_page_blocker()
                raise RuntimeError("Conversation navigation unsafe on current page")
            attempt=1
            probe=await navigate()
        while True:
            if not (reuse and attempt==0 and ready(state)):
                predicate="()=>{const s=("+probe+")();return "+"&&".join("s."+k+"===true" for k in required)+";}"
                window=(27 if attempt==1 else 16) if cold_retry else 40
                wait_budget=min(window,max(.01,remaining(50)-3))
                await watch.wait(wait_dom(self,predicate,timeout=wait_budget))
                # Always read fresh flags, even if the observer reported ready.
                state=await read(probe)
            report("checked",state,reused=reuse)
            if ready(state):
                break
            failed=[k for k in required if not isinstance(state,dict) or state.get(k) is not True]
            logger.warning("Conversation readiness failed: %s",",".join(failed) or "unstable")
            await self._raise_page_blocker()
            watch.check()
            # Retry only a known requested route with no draft, no active
            # generation, no login/challenge and a verified owned socket.
            # No retry on wrong route, missing evidence or transport failure.
            lease=getattr(self,"_foreground_lease",None)
            trace=active_trace.get() or {}
            submitted="send_attempt" in trace.get("marks",{})
            safe=(cold_retry and attempt==1 and not submitted and lease is not None
                  and getattr(lease,"released",True) is False and getattr(lease,"target",None)==target
                  and lease is initial_lease
                  and isinstance(state,dict) and state.get("route") is True
                  and state.get("document_changed") is True and state.get("document_ready") is True
                  and state.get("idle") is True and state.get("no_challenge") is True
                  and state.get("login_visible") is False and state.get("draft_present") is False
                  and state.get("page_visible") is True and state.get("focused") is True
                  and (state.get("editor_empty") is True or
                       (state.get("editor_present") is False and state.get("hidden_composer_text") is not True))
                  and watch.status is None and deadline-time.monotonic()>5)
            if not safe:
                report("rejected",state,failed=failed,retry=False)
                error=RuntimeError("Conversation readiness failed: "+(",".join(failed) or "unstable"))
                error.navigation_failed_checks=failed
                error.navigation_attempts=attempt
                error.conversation_id=conversation_id
                raise error
            identity()
            from .rest_owned_pool import BackgroundLease,ForegroundLease
            if isinstance(lease,BackgroundLease):
                lease.assert_identity()
            elif not isinstance(lease,ForegroundLease) or not self.has_owned_target:
                raise RuntimeError("Navigation retry lease unavailable")
            lease.gate.guard.check()
            # Also check recognized rate-limit/login/challenge notices; a
            # missing composer is expected on this recovery path.
            await lease.gate.guard.observe_browser(self)
            identity()
            report("retry",state,failed=failed,retry=True)
            attempt=2
            probe=await navigate()
            reuse=False
        identity()
        if not self._is_url_at_conversation(await self._js_strict("location.href",timeout=remaining(3)),conversation_id):
            raise RuntimeError("Requested conversation displaced")
        identity()
        self._current_conv_id=conversation_id
        report("ready",state,reused=reuse)
        logger.info("Conversation ready in %.3fs (reused=%s attempts=%d)",time.monotonic()-started,reuse,attempt)

    @staticmethod
    def _is_url_at_conversation(url: str, conversation_id: str) -> bool:
        """Exact path-segment match: is *url* at ``/c/{conversation_id}``?

        Handles both non-project URLs (``/c/{id}``) and project-scoped URLs
        (``/g/{gizmo_id}/c/{id}``). Finds the ``c`` path segment and checks
        if the segment immediately after it matches the conversation ID.
        Query strings and trailing slashes are tolerated; a different
        conversation id or a non-conversation URL returns False.
        """
        if not url or not conversation_id:
            return False
        try:
            parsed = urllib.parse.urlparse(url)
        except ValueError:
            return False
        if parsed.scheme != "https" or parsed.netloc.lower() != "chatgpt.com":
            return False
        parts = [p for p in parsed.path.split("/") if p]
        # Find the ("c", conversation_id) adjacent pair — the conversation
        # route marker in both non-project (["c", "{id}"]) and project-scoped
        # (["g", "{gizmo}", "c", "{id}"]) URL shapes. Using the adjacent pair
        # (rather than just finding the first "c") avoids false-positives if
        # a "c" segment appears earlier in a different context.
        return any(
            parts[i] == "c" and parts[i + 1] == conversation_id
            for i in range(len(parts) - 1)
        )

    async def _is_live_conversation_url(self, conversation_id: str) -> bool:
        """Read ``location.href`` and check it is at *conversation_id*.

        Returns False on any read/parse failure rather than raising — callers
        that need fail-closed behavior use ``ensure_current_conversation``,
        which turns an unreadable URL into a navigation attempt.
        """
        try:
            url = await self._js_strict("location.href")
        except CDPJSError:
            return False
        return self._is_url_at_conversation(url or "", conversation_id)

    async def ensure_current_conversation(self, conversation_id: str) -> None:
        """Guarantee the live tab is at *conversation_id* before sending.

        If the live URL already matches, returns without navigating. Otherwise
        navigates and verifies the landing. Raises if the tab cannot be brought
        to the requested conversation — fail-closed, never silently proceeding
        into an unknown tab state. ``_current_conv_id`` is only set on success
        (by ``navigate_conversation``); on failure it is cleared if it matched.
        """
        if await self._is_live_conversation_url(conversation_id):
            return
        await self.navigate_conversation(conversation_id)
        # navigate_conversation raises on failure, so reaching here means it
        # verified the landing. Belt-and-braces: re-check before returning.
        if not await self._is_live_conversation_url(conversation_id):
            if self._current_conv_id == conversation_id:
                self._current_conv_id = None
            raise RuntimeError(f"Failed to restore conversation context: {conversation_id}")

    # ── Message Input ─────────────────────────────────────────

    async def type_message(self, text: str) -> str:
        """Prepare the composer and return the text sent alongside any attachment."""
        return await self._dom.type_message(text)

    async def _detect_select_all_modifier(self) -> int:
        """Return the CDP modifiers value for select-all on the live platform.

        Delegated to ChatGPTDom (Phase 5 PR3 extraction)."""
        return await self._dom._detect_select_all_modifier()

    async def _verify_composer_text(self, selector: str, expected: str) -> bool:
        """Canonical-equality check: does the composer hold *expected*?

        Delegated to ChatGPTDom (Phase 5 PR3 extraction)."""
        return await self._dom._verify_composer_text(selector, expected)

    async def click_send(self) -> None:
        """Dispatch the composer send click through the DOM helper."""
        await self._dom.click_send()

    # ── Response Retrieval ────────────────────────────────────

    async def _read_assistant_count_baseline(self) -> int:
        """Read the pre-send assistant-message count with bounded retry + fail-closed.

        This baseline is the completion detector's reference point: Phase-1
        waits for ``current_count > initial_count``. If this returns 0 on a
        conversation that already has assistant messages, the detector
        immediately treats a pre-existing assistant node as "new" and returns
        the previous turn's text (stale-return).

        The old code fell back to ``initial_count = 0`` on any JS failure —
        the dominant root cause of stale-return during the parallel-tabs
        operational validation. This helper retries, logs structured
        diagnostics, and raises if it cannot establish a trusted baseline.
        """
        import time as _time

        selector = (
            "document.querySelectorAll("
            "'[data-message-author-role=\"assistant\"]'"
            ").length"
        )
        user_selector = (
            "document.querySelectorAll("
            "'[data-message-author-role=\"user\"]'"
            ").length"
        )
        max_attempts = 3
        for attempt in range(1, max_attempts + 1):
            t0 = _time.monotonic()
            err: Exception | None = None
            try:
                raw = await self._js_strict(selector)
            except CDPJSError as e:
                err = e
            else:
                try:
                    # Explicit parse — do NOT use truthiness (numeric 0 from
                    # CDP is falsy but valid for a fresh chat). ChatGPT's
                    # review caught that `raw and int(raw)` rejects numeric 0.
                    count = int(raw)
                except (ValueError, TypeError) as e:
                    err = e
                else:
                    if count < 0:
                        err = ValueError(f"negative assistant count: {count}")

            # If we got a valid count, log + return.
            if err is None:
                elapsed_ms = int((_time.monotonic() - t0) * 1000)
                # Best-effort user-count for diagnostics (non-fatal).
                try:
                    user_raw = await self._js_strict(user_selector)
                    user_count = int(user_raw)
                except (CDPJSError, ValueError, TypeError):
                    user_count = None
                logger.info(
                    "send_baseline: attempt=%d assistant_count=%d "
                    "user_count=%s elapsed_ms=%d conv_id=%s",
                    attempt,
                    count,
                    user_count,
                    elapsed_ms,
                    self._current_conv_id or "(none)",
                )
                # Store for send-acknowledgment baseline (ChatGPT review A).
                self._pre_send_user_count = user_count
                return count

            # Retry or fail-closed.
            if attempt < max_attempts:
                logger.warning(
                    "send_baseline_failed: attempt=%d error=%s "
                    "conv_id=%s — retrying",
                    attempt,
                    err,
                    self._current_conv_id or "(none)",
                )
                await asyncio.sleep(0.3 * attempt)
            else:
                logger.error(
                    "send_baseline_unavailable: attempts=%d last_error=%s "
                    "conv_id=%s — refusing to send with untrusted baseline "
                    "(stale-return risk)",
                    attempt,
                    err,
                    self._current_conv_id or "(none)",
                )
                raise SendReadinessError(
                    f"Cannot establish pre-send assistant-count baseline "
                    f"after {max_attempts} attempts: {err}. Refusing to send "
                    f"with an untrusted baseline (would risk stale-return)."
                ) from err
        # Unreachable (the loop either returns or raises).
        raise SendReadinessError("send_baseline: exhausted retries unexpectedly")

    async def _verify_send_acknowledged(self) -> bool | None:
        """Observe a new user turn and cleared editor within the 3s budget."""
        from .dom_wait import wait_dom
        baseline=getattr(self,"_pre_send_user_count",None)
        if type(baseline) is not int or baseline<0:
            return None
        editor=visible_editor(json.dumps(COMPOSER_SELECTOR+", "+COMPOSER_FALLBACK_SELECTOR))
        state=("(()=>{const e="+editor+";"
               "if(location.origin!=='https://chatgpt.com'||!e)return null;"
               "return {count:document.querySelectorAll('[data-message-author-role=user]').length,"
               "empty:!(e.value||e.innerText||e.textContent||'').trim()};})()")
        predicate=("()=>{const s="+state+";return !!s&&s.count>"+
                   str(baseline)+"&&s.empty===true;}")
        try:
            if await wait_dom(self,predicate,timeout=3):
                return True
        except Exception:
            return None
        # The independent anchored-turn probe can still confirm the click.
        return False

    async def _capture_pre_send_fallback_anchor(self, text: str):
        """A2: build the pre-send fallback TurnAnchor (NO captured UUID yet).

        Called between the baseline count and ``type_message``. The UUID is
        populated AFTER ``click_send`` via ``anchor.with_captured_id(uuid)``.

        Modes:
          - ``fresh_chat``: ``_current_conv_id`` is None (new chat). Text-only
            anchor; correlation by sent_text after conv_id resolves.
          - ``existing_conversation``: ``_current_conv_id`` set AND backend
            anchor fetch succeeds. Records latest user/assistant node-id/time.
          - ``degraded_existing``: ``_current_conv_id`` set but backend anchor
            fetch failed (transient). Falls back to sent_text + wall-clock
            freshness. Auth failure propagates hard (never degrades).

        The wall-clock (``pre_send_wall_time``) is always captured, even in
        ``existing_conversation`` mode, so the degraded freshness floor is
        available if the backend anchor later proves wrong.
        """
        import time as _time

        from .turn_anchor import TurnAnchor

        pre_send_wall = _time.time()
        conv_id = self._current_conv_id

        if conv_id is None:
            # Fresh chat — no backend anchor possible until URL resolves.
            return TurnAnchor(
                sent_text=text, mode="fresh_chat",
                pre_send_wall_time=pre_send_wall,
                conversation_id_at_capture=None,
            )

        # Existing conversation — fetch the pre-send backend mapping for anchor.
        try:
            mapping = await self._backend_client._fetch_recent_conversation_projection(conv_id)
            nodes = mapping.get("nodes") or {}
            # Find latest user + assistant nodes by create_time.
            latest_user_id, latest_user_ct = None, None
            latest_asst_id, latest_asst_ct = None, None
            for _nid, node in nodes.items():
                role = node.get("role") or ""
                ct = float(node.get("create_time") or 0)
                if role == "user" and (latest_user_ct is None or ct > latest_user_ct):
                    latest_user_id = node.get("id") or _nid
                    latest_user_ct = ct
                elif role == "assistant" and (latest_asst_ct is None or ct > latest_asst_ct):
                    latest_asst_id = node.get("id") or _nid
                    latest_asst_ct = ct
            return TurnAnchor(
                sent_text=text, mode="existing_conversation",
                latest_user_node_id=latest_user_id,
                latest_user_create_time=latest_user_ct,
                latest_assistant_node_id=latest_asst_id,
                latest_assistant_create_time=latest_asst_ct,
                pre_send_wall_time=pre_send_wall,
                conversation_id_at_capture=conv_id,
            )
        except Exception as e:
            # Transient backend failure — degrade to wall-clock freshness.
            # AuthExpiredError propagates (caller's responsibility).
            from .cdp_driver import AuthExpiredError
            if isinstance(e, AuthExpiredError):
                raise
            logger.warning(
                "turn_anchor_degraded: backend anchor fetch failed for %s: %s — "
                "using degraded_existing mode (sent_text + wall-clock freshness)",
                conv_id, e,
            )
            return TurnAnchor(
                sent_text=text, mode="degraded_existing",
                pre_send_wall_time=pre_send_wall,
                conversation_id_at_capture=conv_id,
            )

    async def _raise_page_blocker(self):
        """Read-only diagnostic; never solve a challenge or mutate the chat."""
        from .rest_owned_pool import AccountGuard
        flags=await self._js_strict(AccountGuard.readiness_expression(),timeout=3)
        if isinstance(flags,dict):
            if flags.get("challenge") is True:
                raise CloudflareChallengeError()
            if flags.get("login") is True:
                raise AuthExpiredError()
            notice=flags.get("notice","")
            if isinstance(notice,str) and is_rate_limited_text(notice):
                raise RateLimitError.from_text(notice)

    async def send_and_stream(
        self,
        text: str,
        timeout: float = 120,
        *,
        budgets=None,
        model: str | None = None,
        buffered: bool = False,
        live: bool = False,
        literal: bool = False,
    ) -> AsyncIterator[StreamChunk]:
        """Submit once and consume only the correlated original network stream."""
        from .kestrel import mark, audit_event, measure_phase, mark_label, active_trace
        from .identity_listener import hash_sent_text
        from .network_reply import NetworkReplyError
        from .console_helpers import send_report
        mark("send_start")
        send_started=time.monotonic()
        self._assert_owned_tab_required()
        capture_scope=None
        helper_task=None
        helper_outcome=None
        helper_report={}
        ui_rate_error=None
        trace=active_trace.get()
        request_id=trace["id"] if trace else None
        if self._identity_listener is None or not await self._identity_listener.reenable_if_stale():
            raise NetworkReplyError("network_listener_unavailable")
        mark("listener_check_end")
        listener_ready_at=time.monotonic()
        try:
            from .dom_wait import wait_dom
            helper_ready = """typeof window.sendMessage==='function' && (typeof window.CGPT?.status!=='function' || window.CGPT.status()?.busy!==true) && (typeof window.isSendBusy!=='function' || !window.isSendBusy()) && [...document.querySelectorAll('[contenteditable=true][role=textbox],textarea#prompt-textarea,input[placeholder="Ask ChatGPT"],textarea[placeholder="Ask ChatGPT"]')].some(e=>{const r=e.getBoundingClientRect();return r.width>0&&r.height>0&&getComputedStyle(e).visibility==='visible'&&!e.matches(':disabled,[readonly],[aria-disabled=true]')&&!e.closest('[inert]')})"""
            if not await wait_dom(self,"()=>("+helper_ready+")",timeout=10):
                await self._raise_page_blocker()
                logger.warning("SEND_HELPER request_id=%s target=%s status=helper_not_ready",request_id,self._target_id)
                raise NetworkReplyError("send_helper_unavailable_or_busy")
            mark("composer_input_end")
            editor_ready_at=time.monotonic()
            if self._identity_listener is not None and self._identity_listener.is_alive():
                capture_scope = self._identity_listener.arm_capture_scope(
                    expected_text_hash=hash_sent_text(text),
                    expected_text=text,
                    conversation_id=self._current_conv_id,
                    target_id=self._target_id,
                )
            if capture_scope is None:
                raise NetworkReplyError("network_listener_unavailable")
            capture_scope.literal_composer=literal
            capture_scope.network.preserve_live_boundaries=bool(live and buffered)
            st=capture_scope.send_trace
            st.update(literal_composer=literal,target=self._target_id,input_chars=len(text),
                listener_ready_ms=round((listener_ready_at-send_started)*1000,3),
                editor_ready_ms=round((editor_ready_at-listener_ready_at)*1000,3))
            if st.enabled:
                st.stamps.update(send_start=send_started,editor_ready=editor_ready_at)
            st.mark("scope_armed")
            mark("guard_start")
            foreground = self._foreground_lease
            if foreground is not None:
                await foreground.verify()
            elif self._submission_guard is not None:
                await self._submission_guard(self)
            mark("guard_end")
            st.mark("guard_end")
            self._console_diagnostics.begin(text)
            helper_started=time.monotonic()
            helper_timeout_ms=300000 if len(text)>16000 else 15000
            effective_timeout=timeout if timeout is not None else (budgets.hard_timeout_seconds if budgets else 120)
            helper_timeout_ms=min(helper_timeout_ms,max(1000,int(effective_timeout*1000)))
            # V8 uses timeout (not timeoutMs). Keep its draft protection and
            # internal insertion fallback; never issue a second send.
            expression="""(async()=>{if(location.origin!=='https://chatgpt.com'||!(%s))return {status:'helper_not_ready',success:false,code:'HELPER_NOT_READY',sent:false};const r=await window.sendMessage(%s,{timeout:%d,replaceDraft:false,send:true});return {status:r?.status,code:r?.code,stage:r?.stage,success:r?.success,sent:r?.sent,verified:r?.verified,method:r?.method,version:r?.version,mutationMs:r?.mutationMs,insertMs:r?.insertMs,clickMs:r?.clickMs,elapsedMs:r?.elapsedMs,characters:r?.characters};})()"""%(helper_ready,("traceExpected" if capture_scope.send_trace.enabled else json.dumps(text,ensure_ascii=True)),helper_timeout_ms)
            # Optional strict preflight. The installed helper supports an
            # insertion-only transaction (send:false). It must explicitly
            # verify the draft and report sent:false before the sole send.
            # Audit mode intentionally keeps the existing one-call path.
            from .input_guard import mode as input_guard_mode
            strict_input = input_guard_mode()=="strict"
            if literal:
                from .literal_composer import wrap_expression
                expected_arg="traceExpected" if capture_scope.send_trace.enabled else json.dumps(text,ensure_ascii=True)
                # Use the local expected binding rather than embedding the
                # caller text a second time in the send expression.
                guarded_send=expression.replace("window.sendMessage("+expected_arg+",","window.sendMessage(expected,",1).replace("timeout:"+str(helper_timeout_ms)+",replaceDraft", "timeout:guardRemaining,replaceDraft",1)
                expression=wrap_expression(expected_arg,helper_timeout_ms,guarded_send,
                    defer_disabled=foreground is not None and bool(getattr(self,"has_owned_target",False)))
            elif strict_input:
                guard_expression = """(async(expected)=>{
const origin=performance.timeOrigin,path=location.pathname;
const start=performance.now();
const limit=%d;
const opts={timeout:limit,replaceDraft:false,send:false};
if(location.origin!=='https://chatgpt.com'||typeof window.sendMessage!=='function')return {status:'failed',success:false,sent:false,code:'INPUT_GUARD_DRAFT_UNVERIFIED',inputGuardMatched:false};
const r=await window.sendMessage(expected,opts);
const elapsed=performance.now()-start;
const reject=()=>({status:'failed',success:false,sent:false,code:'INPUT_GUARD_DRAFT_MISMATCH',inputGuardDraftMs:elapsed,inputGuardMatched:false});
if(r?.success!==true||r?.status!=='draft_ready'||r?.verified!==true||r?.sent!==false)return {status:'failed',success:false,sent:r?.sent===false?false:null,code:'INPUT_GUARD_DRAFT_UNVERIFIED',inputGuardDraftMs:elapsed,inputGuardMatched:false};
if(location.origin!=='https://chatgpt.com'||location.pathname!==path||performance.timeOrigin!==origin)return reject();
const editors=[...document.querySelectorAll('[contenteditable=true][role=textbox],textarea#prompt-textarea,#prompt-textarea')].filter(e=>e.getClientRects().length);
if(editors.length!==1)return reject();
const e=editors[0];
const candidates=[e.innerText,e.textContent,e.value].filter(v=>typeof v==='string');
// Exact characters (outer formatting whitespace only); never guess or
// coerce JSON values. The actual POST is checked independently in Python.
if(!candidates.some(v=>v.trim()===expected.trim()))return reject();
const guardRemaining=Math.floor(limit-(performance.now()-start));
if(guardRemaining<1000)return reject();
const sent=await (%s);
return {...sent,inputGuardDraftMs:elapsed,inputGuardMatched:true};
})(%s)"""
                expected_arg="traceExpected" if capture_scope.send_trace.enabled else json.dumps(text,ensure_ascii=True)
                guarded_send=expression.replace("timeout:"+str(helper_timeout_ms)+",replaceDraft", "timeout:guardRemaining,replaceDraft",1)
                expression=guard_expression % (helper_timeout_ms,guarded_send,expected_arg)
            # Passive, bounded browser diagnostics. No fetch override or
            # synthetic clicks. Keep all timestamps in the browser clock.
            if capture_scope.send_trace.enabled:
                observer = """(async(traceExpected)=>{
const start=performance.now(),wall=performance.timeOrigin+start,now=()=>performance.now()-start;
const t={browser_start_wall_ms:wall,input_events:0,mutation_events:0,click_events:0,stage_changes:[]};
const editor='[contenteditable=true][role=textbox],textarea#prompt-textarea,#prompt-textarea';
const norm=v=>v.replace(/\\r\\n?/g,'\\n').replace(/\\u00a0/g,' ').normalize('NFC');
const expected=norm(traceExpected);
const findEditor=()=>[...document.querySelectorAll(editor)].find(e=>e.getClientRects().length);
const snap=(e,prefix)=>{
 if(!e)return;
 const raw=typeof e.value==='string'?e.value:(e.innerText??e.textContent??'');
 if(raw.length>2097152)return;
 const v=norm(raw);
 t[prefix+'_chars']=[...v].length;t[prefix+'_matches']=v===expected;
};
const path=e=>e.composedPath().filter(x=>x instanceof Element);
const input=e=>{const el=path(e).find(x=>x.matches(editor));if(el){const n=now();t.first_input_ms??=n;t.last_input_ms=n;t.input_events++;}};
const click=e=>{
 const elements=path(e), btn=elements.find(x=>x.matches('button,[role=button],input[type=submit]'));
 if(!btn)return;
 t.click_events++;t.first_button_click_ms??=now();
 const id=btn.getAttribute('data-testid')||'',label=btn.getAttribute('aria-label')||'';
 const known=id==='send-button'||id==='composer-submit-button'||(/^(send|submit)( prompt| message)?$/i).test(label);
 const form=btn.closest('form');const submit=btn.matches('button[type=submit],input[type=submit]')&&!!form?.querySelector(editor);
 if(known||submit){const n=now();t.send_click_ms??=n;t.send_click_wall_ms??=wall+n;snap(findEditor(),'click_editor');}
};
const key=e=>{if(e.key==='Enter'&&!e.shiftKey&&path(e).some(x=>x.matches(editor)))t.enter_ms??=now();};
const ed=findEditor();snap(ed,'initial_editor');
const mo=new MutationObserver(records=>{const n=now();t.first_mutation_ms??=n;t.last_mutation_ms=n;t.mutation_events+=records.length;});
if(ed)mo.observe(ed,{childList:true,subtree:true,characterData:true});
const allowed=new Set(['initializing','finding_editor','checking_draft','inserting','verifying','waiting_for_send','sending','confirming','completed']);
let prev=null,lastTick=now(),lag=0;
const poll=setInterval(()=>{const n=now();lag=Math.max(lag,n-lastTick-100);lastTick=n;
 try{const state=typeof window.sendStatus==='function'?window.sendStatus():null;const stage=state?.stage;
 if(allowed.has(stage)&&stage!==prev&&t.stage_changes.length<24){t.stage_changes.push({stage,ms:n});prev=stage;}}catch{}
},100);
window.addEventListener('input',input,true);window.addEventListener('click',click,true);window.addEventListener('keydown',key,true);
try{const result=await (%s);t.browser_elapsed_ms=now();return {...result,sendTrace:t};}
finally{clearInterval(poll);t.max_timer_lag_ms=Math.max(0,lag);mo.disconnect();window.removeEventListener('input',input,true);window.removeEventListener('click',click,true);window.removeEventListener('keydown',key,true);}
})(%s)"""
                expression=observer % (expression,json.dumps(text,ensure_ascii=True))
            original_socket=self._ws
            deadline=helper_started+effective_timeout

            async def submit_once():
                # No reconnect/replay: a transport failure cannot prove that
                # the browser did not submit. The scoped SSE remains authoritative.
                nonlocal helper_outcome,helper_report,ui_rate_error
                from .identity_listener import CaptureResult
                from .send_limit import detect
                deferred_no_send=False
                def can_inspect():
                    return (foreground is not None and not capture_scope._closed
                            and capture_scope.send_posts==0 and self.is_connected
                            and self._ws is original_socket and self._target_id==capture_scope.target_id
                            and time.monotonic()<deadline)
                def confirmed_limit(found):
                    nonlocal ui_rate_error
                    ui_rate_error=RateLimitError("ChatGPT message limit reached.",
                        retry_after=found["retry_after"],source=found["source"],
                        retry_after_estimated=found["retry_after_estimated"],not_submitted=True)
                    if trace is not None:
                        # Keep a previous completed turn (e.g. format repair)
                        # distinct from this verified unsent attempt.
                        attempt=trace.get("_bridge_active_attempt")
                        if attempt is not None:attempt["submission_state"]="not_submitted"
                        if "submitted" not in trace.get("marks",{}):trace["ui_rate_limit_no_send"]=True
                    capture_scope.send_trace.update(ui_rate_limit=True,**found)
                    audit_event("rate_limit_detected",**found,message_submitted=False)
                    logger.warning("SEND_RATE_LIMIT request_id=%s target=%s source=%s retry_after=%s estimated=%s",
                        request_id,capture_scope.target_id,found["source"],found["retry_after"],found["retry_after_estimated"])
                    capture_scope.capture_reason="ui_rate_limit"
                    capture_scope._resolve(CaptureResult(reason="ui_rate_limit"))
                try:
                    capture_scope.send_trace.mark("helper_dispatch")
                    reply=await self._cdp("Runtime.evaluate",{"expression":expression,"awaitPromise":True,
                        "returnByValue":True,"timeout":helper_timeout_ms+9000},
                        timeout=helper_timeout_ms/1000+10,_retry=False)
                    if "error" in reply or reply.get("result",{}).get("exceptionDetails"):
                        status="cdp_error" if "error" in reply else "javascript_exception"
                        helper_report={"status":status,"helper_code":status.upper()}
                    else:
                        value=reply.get("result",{}).get("result",{}).get("value")
                        if (literal and isinstance(value,dict) and value.get("literalDeferred") is True
                            and value.get("sent") is False and value.get("verified") is True
                            and value.get("literalDraftVerified") is True):
                            # The first command only inserted/verified the draft.
                            # Read the disabled Send tooltip before the *sole*
                            # real send; never resume after a POST or scope drift.
                            from .literal_composer import resume_expression
                            deferred_no_send=True
                            doc,path=value.get("literalDocument"),value.get("literalPath")
                            found=await detect(self,foreground) if can_inspect() else None
                            if found and can_inspect():
                                confirmed_limit(found)
                                value={**value,"status":"failed","success":False,"code":"MESSAGE_LIMIT_REACHED"}
                            elif (can_inspect() and type(doc) in (int,float) and isinstance(path,str)
                                  and path.startswith("https://chatgpt.com/")):
                                await foreground.verify()
                                remaining_ms=int(min(deadline-time.monotonic(),helper_timeout_ms/1000-(time.monotonic()-helper_started))*1000)
                                if can_inspect() and remaining_ms>=1000:
                                    deferred_no_send=False
                                    reply=await self._cdp("Runtime.evaluate",{"expression":resume_expression(text,doc,path,remaining_ms),
                                        "awaitPromise":True,"returnByValue":True,"timeout":remaining_ms+9000},
                                        timeout=remaining_ms/1000+10,_retry=False)
                                    value=reply.get("result",{}).get("result",{}).get("value")
                                else:
                                    value={"status":"failed","success":False,"sent":False,"code":"TIMEOUT","stage":"waiting_for_send"}
                            else:
                                value={"status":"failed","success":False,"sent":False,"code":"LITERAL_COMPOSER_DRAFT_MISMATCH"}
                        # Nonliteral sends and late UI limits may also return
                        # a definite unsent helper failure. Never hover after
                        # a click/POST or while a real helper is still running.
                        if (ui_rate_error is None and isinstance(value,dict) and value.get("sent") is False
                            and value.get("stage")=="waiting_for_send" and can_inspect()):
                            found=await detect(self,foreground)
                            if found and can_inspect():confirmed_limit(found)
                        capture_scope.send_trace.mark("helper_return")
                        capture_scope.send_trace.helper(value)
                        helper_report=send_report(value)
                        status=helper_report["status"]
                        if literal and isinstance(value,dict):
                            from .identity_listener import CaptureResult
                            code=value.get("code")
                            if (isinstance(code,str) and code.startswith("LITERAL_COMPOSER_")
                                    and value.get("sent") is False and capture_scope.send_posts==0):
                                capture_scope.capture_reason="literal_composer_draft_unverified"
                                capture_scope._resolve(CaptureResult(reason=capture_scope.capture_reason))
                        if strict_input and isinstance(value,dict):
                            from .identity_listener import CaptureResult
                            if (value.get("code") in ("INPUT_GUARD_DRAFT_MISMATCH","INPUT_GUARD_DRAFT_UNVERIFIED")
                                    and value.get("sent") is False and capture_scope.send_posts==0):
                                capture_scope.capture_reason="input_guard_draft_unverified"
                                capture_scope._resolve(CaptureResult(reason=capture_scope.capture_reason))
                except asyncio.CancelledError:
                    logger.warning("SEND_HELPER request_id=%s target=%s status=cancelled",request_id,capture_scope.target_id)
                    raise
                except RateLimitError as exc:
                    # Only the deferred pre-send lease verification can raise
                    # this inside submit_once. No actual send was invoked.
                    if deferred_no_send and can_inspect():
                        confirmed_limit({"source":getattr(exc,"source",None) or "account_cooldown",
                                         "retry_after":exc.retry_after,
                                         "retry_after_estimated":getattr(exc,"retry_after_estimated",False)})
                    status="failed"
                    helper_report={"status":status,"helper_code":"MESSAGE_LIMIT_REACHED","sent":False}
                except TimeoutError:
                    status="submission_timeout"
                    helper_report={"status":status,"helper_code":"TIMEOUT"}
                except Exception:
                    status="transport_error"
                    helper_report={"status":status,"helper_code":"TRANSPORT_ERROR"}
                helper_outcome=status
                capture_scope.send_trace.mark("helper_return")
                capture_scope.send_trace.update(helper_status=status,helper_code=helper_report.get("helper_code"),
                    helper_click_ms=helper_report.get("clickMs"),helper_insert_ms=helper_report.get("insertMs"),
                    helper_mutation_ms=helper_report.get("mutationMs"))
                if capture_scope.send_trace.closed:
                    capture_scope.send_trace.emit("helper_return")
                elapsed=round((time.monotonic()-helper_started)*1000,3)
                (logger.info if status=="submission_indicated" and helper_report.get("success") is True else logger.warning)(
                    "SEND_HELPER request_id=%s target=%s network_request_id=%s elapsed_ms=%.3f %s",
                    request_id,capture_scope.target_id,capture_scope.observed_request_id,elapsed,
                    json.dumps(helper_report,separators=(",",":")))
                audit_event("send_helper",elapsed_ms=elapsed,**helper_report)
                return status

            # Arm the listener before starting the only possible submission.
            # Never gate verified SSE delivery on the JavaScript Promise.
            mark("send_attempt")
            helper_task=asyncio.create_task(submit_once())
            # A deferred unsent draft may resume only while its capture
            # scope, owned lease and original session remain active.
            pending=getattr(self,"_pending_send_helpers",None)
            if pending is None:
                pending=self._pending_send_helpers=set()
            pending.add(helper_task)
            helper_task.add_done_callback(pending.discard)

            mark("observer_start")
            identity_timeout=min(effective_timeout,helper_timeout_ms/1000+5)
            with measure_phase("identity_wait_ms"):
                captured_uuid=await self._identity_listener.wait_for_captured_uuid(timeout=identity_timeout)
            capture_scope.send_trace.mark("identity_resumed")
            if capture_scope.observed_status==401:
                raise AuthExpiredError()
            if capture_scope.observed_status==429:
                raise RateLimitError("Upstream rate limited",retry_after=capture_scope.observed_retry_after or RATE_LIMIT_DEFAULT_RETRY_AFTER)
            if capture_scope.observed_status==413:
                raise NetworkReplyError("upstream_payload_too_large",capture_scope.observed_request_id)
            if capture_scope.observed_status==403:
                await self._raise_page_blocker()
                raise NetworkReplyError("upstream_forbidden",capture_scope.observed_request_id)
            if not captured_uuid:
                if ui_rate_error is not None and capture_scope.send_posts==0:
                    raise ui_rate_error
                if not self.is_connected:
                    raise CDPReconnectError("Browser disconnected during submission")
                reason=capture_scope.network.failed or capture_scope.capture_reason or "unknown"
                if reason in ("processing","no_send_post") and helper_outcome:
                    reason="send_helper_"+helper_outcome
                failure=NetworkReplyError("message_identity_unverified:"+reason,
                    capture_scope.observed_request_id)
                failure.helper_report=helper_report
                raise failure
            mark("submitted")
            mark_label("ack_source","identity")
            mark("acknowledged")
            if foreground is not None:
                foreground.release()
            if self._breakers:
                self._breakers.record_success(BreakerKind.COMPOSER_SEND_READINESS)
            network_wait_started=time.monotonic()
            n=capture_scope.network
            def check_live_identity():
                if (not self.is_connected or self._ws is not original_socket
                        or self._target_id!=capture_scope.target_id or capture_scope.send_posts!=1
                        or not capture_scope.observed_request_id or capture_scope.observed_status!=200):
                    raise NetworkReplyError("network_identity_unverified",capture_scope.observed_request_id,n.conversation_id)
            if live and buffered:
                async for update in n.updates(captured_uuid,timeout=max(0,deadline-time.monotonic()),
                                             idle=60 if model and "thinking" in model else 30,live=True,revisions=True):
                    check_live_identity()
                    mark("first_content")
                    mark("last_content",replace=True)
                    yield StreamChunk(delta=update.text,replace_snapshot=update.replace)
                result=n.result(captured_uuid)
            else:
                result=await n.wait(captured_uuid,timeout=max(0,deadline-time.monotonic()),
                                    idle=60 if model and "thinking" in model else 30)
            if capture_scope.observed_status==401:
                raise AuthExpiredError()
            if capture_scope.observed_status==429:
                raise RateLimitError("Upstream rate limited",retry_after=capture_scope.observed_retry_after or RATE_LIMIT_DEFAULT_RETRY_AFTER)
            if capture_scope.observed_status==413:
                raise NetworkReplyError("upstream_payload_too_large",capture_scope.observed_request_id)
            if capture_scope.observed_status==403:
                await self._raise_page_blocker()
                raise NetworkReplyError("upstream_forbidden",capture_scope.observed_request_id)
            if not self.is_connected or self._ws is not original_socket:
                raise NetworkReplyError("browser_disconnected",capture_scope.observed_request_id,n.conversation_id)
            recovered=False
            if result is None and n.recovery_eligible(captured_uuid):
                from .terminal_recovery import reconcile_terminal_public_snapshot
                result=await reconcile_terminal_public_snapshot(self,n,capture_scope,captured_uuid,original_socket,deadline)
                recovered=result is not None
            if (not result or self._target_id!=capture_scope.target_id or self._ws is not original_socket
                    or capture_scope.send_posts!=1 or not capture_scope.observed_request_id):
                reason=n.failed or "network_identity_unverified"
                raise NetworkReplyError(reason,capture_scope.observed_request_id,n.conversation_id)
            cid,answer=result
            self._current_conv_id=cid
            mark("first_content")
            mark("last_content",replace=True)
            mark("observer_end")
            if trace is not None:
                trace["sse_done_wall_ns"]=n.done_wall_ns
                trace["sse_done_monotonic"]=n.done_at
                trace["sse_network_request_id"]=capture_scope.observed_request_id
                if recovered:trace["bridge_terminal_recovered"]=True
            verified_at=time.time_ns()
            audit_event("network_reply_complete",conversation_id=cid,network_request_id=capture_scope.observed_request_id,
                        bytes=n.bytes,source="conversation_recovery" if recovered else "sse",sse_done_wall_ns=n.done_wall_ns,
                        verified_wall_ns=verified_at,helper_status=helper_outcome or "pending",
                        ignored_nonpublic_patches=n.ignored_nonpublic_patches,
                        deferred_content_patches=n.deferred_content_patches,
                        recovered_content_snapshots=n.recovered_content_snapshots,**n.live_diagnostics())
            capture_scope.send_trace.update(**n.live_diagnostics())
            logger.info("Network reply verified request_id=%s network_request_id=%s sse_done_wall_ns=%s verified_wall_ns=%s helper_status=%s bytes=%s target=%s",
                        request_id,capture_scope.observed_request_id,n.done_wall_ns,verified_at,helper_outcome or "pending",n.bytes,self._target_id)
            logger.info("NETWORK_PHASE target=%s stage=sse_done wait_ms=%.3f stream_ms=%s first_event_ms=%s",
                        self._target_id,(time.monotonic()-network_wait_started)*1000,
                        round((n.done_at-n.first_event_at)*1000,3) if n.done_at and n.first_event_at else None,
                        round((n.first_event_at-helper_started)*1000,3) if n.first_event_at else None)
            if not buffered: yield StreamChunk(delta=answer)
            yield StreamChunk(delta="",finish_reason="stop",final_text=answer if buffered else None)
        except NetworkReplyError as exc:
            # Headers can arrive after identity resolves but during the
            # stream wait. Preserve the upstream cooldown in either race.
            if capture_scope is not None and capture_scope.observed_status==429:
                raise RateLimitError("Upstream rate limited",retry_after=capture_scope.observed_retry_after or RATE_LIMIT_DEFAULT_RETRY_AFTER) from exc
            details=dict(capture_scope.network.error_details) if capture_scope is not None else {}
            if capture_scope is not None:
                n=capture_scope.network
                details.update(ignored_nonpublic_patches=n.ignored_nonpublic_patches,
                               deferred_content_patches=n.deferred_content_patches,
                               recovered_content_snapshots=n.recovered_content_snapshots)
            exc.sse_details=details
            if (trace is not None and capture_scope is not None and capture_scope.send_posts==1
                    and capture_scope.observed_status==200 and "submitted" in trace.get("marks",{})
                    and exc.conversation_id and capture_scope.network.conversation_id==exc.conversation_id):
                trace["bridge_uncertain_conversation_id"]=exc.conversation_id
            audit_event("network_reply_error",reason=exc.reason,network_request_id=exc.network_request_id,conversation_id=exc.conversation_id,**details)
            logger.warning("Network reply failed request_id=%s target=%s reason=%s network_request_id=%s helper_status=%s",
                           request_id,self._target_id,exc.reason,exc.network_request_id,helper_outcome or "pending")
            raise
        finally:
            self._console_diagnostics.end()
            if capture_scope is not None:
                if trace is not None and capture_scope.input_integrity_unverified:
                    trace["bridge_catalog_input_unverified"]=True
                capture_scope.close()

    async def _fetch_text_for_turn(self, conversation_id: str, anchor):
        """A2 anchored final-text fetch. Delegated to BackendClient.

        Returns a ``TurnTextResult`` (rich status). The detector tail in
        ``send_and_stream`` uses this to resolve the terminal assistant text
        for the submitted turn via the captured anchor.
        """
        return await self._backend_client._fetch_text_for_turn(conversation_id, anchor)

    async def _fetch_end_turn_for_turn(
        self, conversation_id: str, anchor, *, had_non_text_content: bool
    ):
        """A2 anchored completion-status fetch. Delegated to BackendClient.

        Returns a ``TurnEndResult`` (internal status); the detector collapses
        to tri-state via ``collapse_to_end_turn_status``.
        """
        return await self._backend_client._fetch_end_turn_for_turn(
            conversation_id, anchor, had_non_text_content=had_non_text_content,
        )

    async def _conversation_id_from_url(self) -> str:
        """Parse the conversation id from the live tab's location.href.

        Delegated to BackendClient (Phase 5 PR1 extraction)."""
        return await self._backend_client._conversation_id_from_url()

    async def _get_live_conversation_id_best_effort(self) -> str:
        """Resolve the in-flight conversation id by cheapest available source.

        Delegated to BackendClient (Phase 5 PR1 extraction)."""
        return await self._backend_client._get_live_conversation_id_best_effort()

    async def dismiss_rate_limit(self) -> bool:
        """Dismiss ChatGPT's 'Too many requests' pop-up by clicking 'Got it'.

        Delegated to ChatGPTDom (Phase 5 PR3 extraction). Preserved exactly:
        text-targeted click + re-scan, tri-state return (True/False/None).
        """
        return await self._dom.dismiss_rate_limit()

    def _check_auth_in_raw(self, raw: str) -> None:
        """#20: Detect auth failure in raw response text and raise.

        Delegated to BackendClient (Phase 5 PR1 extraction)."""
        self._backend_client._check_auth_in_raw(raw)

    async def _capture_selector_diagnostic(self, selector_name: str) -> None:
        """#5: Capture DOM state when a selector fails to match.

        Delegated to ChatGPTDom (Phase 5 PR3 extraction). Best-effort — never
        raises."""
        await self._dom._capture_selector_diagnostic(selector_name)

    # ── API helpers ───────────────────────────────────────────

    @diagnose("get_models")
    async def get_models(self) -> list[dict]:
        """List available models.

        Delegated to BackendClient (Phase 5 PR1 extraction). @diagnose wraps
        the caller-facing entry point so timing/observability is unchanged.
        """
        return await self._backend_client.get_models()

    @diagnose("get_projects")
    async def get_projects(self) -> list[dict]:
        """List projects. Delegated to BackendClient (Phase 5 PR1 extraction)."""
        return await self._backend_client.get_projects()

    # ── Conversation Management ──────────────────────────────

    @diagnose("get_conversations")
    async def get_conversations(
        self,
        offset: int = 0,
        limit: int = 28,
        order: str = "updated",
    ) -> list[dict]:
        """List recent conversations. Delegated to BackendClient (Phase 5 PR1)."""
        return await self._backend_client.get_conversations(offset, limit, order)

    @diagnose("get_conversation")
    async def get_conversation(self, conversation_id: str) -> dict:
        """Get full conversation detail with message mapping.

        Delegated to BackendClient (Phase 5 PR1 extraction)."""
        return await self._backend_client.get_conversation(conversation_id)

    @diagnose("delete_conversation")
    async def delete_conversation(self, conversation_id: str) -> bool:
        """Delete a conversation. Delegated to BackendClient (Phase 5 PR1)."""
        return await self._backend_client.delete_conversation(conversation_id)

    async def rename_conversation(self, conversation_id: str, title: str) -> bool:
        """Rename a conversation. Delegated to BackendClient (Phase 5 PR1)."""
        return await self._backend_client.rename_conversation(conversation_id, title)

    # ── Project Management ────────────────────────────────────

    @diagnose(
        "create_project",
        capture_js=lambda self: (
            "POST /backend-api/projects",
            {"name": "<arg>", "instructions": "<arg>", "memory_scope": "<arg>"},
        ),
    )
    async def create_project(
        self,
        name: str,
        instructions: str = "",
        memory_scope: str = "project_v2",
    ) -> dict:
        """Create a new ChatGPT project. Delegated to BackendClient (Phase 5 PR1)."""
        return await self._backend_client.create_project(name, instructions, memory_scope)

    @diagnose(
        "update_project_instructions",
        capture_js=lambda self: (
            "PATCH /backend-api/projects/{id}",
            {"instructions": "<arg>"},
        ),
    )
    async def update_project_instructions(
        self,
        project_id: str,
        instructions: str,
    ) -> bool:
        """Update a project's custom instructions.

        Delegated to BackendClient (Phase 5 PR1 extraction)."""
        return await self._backend_client.update_project_instructions(project_id, instructions)

    async def get_project_detail(self, project_id: str) -> dict:
        """Get full project/gizmo detail. Delegated to BackendClient (Phase 5 PR1)."""
        return await self._backend_client.get_project_detail(project_id)

    # ── Archive Conversation ────────────────────────────────

    @diagnose(
        "archive_conversation",
        capture_js=lambda self: (
            "PATCH /backend-api/conversation/{id}",
            {"archive": "<arg>"},
        ),
    )
    async def archive_conversation(self, conversation_id: str, archive: bool = True) -> bool:
        """Archive or unarchive a conversation. Delegated to BackendClient (Phase 5 PR1)."""
        return await self._backend_client.archive_conversation(conversation_id, archive)

    # ── Memory Management ─────────────────────────────────────

    @diagnose("get_memories")
    async def get_memories(self) -> list[dict]:
        """List all ChatGPT memories. Delegated to BackendClient (Phase 5 PR1)."""
        return await self._backend_client.get_memories()

    @diagnose("create_memory")
    async def create_memory(self, content: str) -> dict:
        """Create a memory via chat. Delegated to BackendClient (Phase 5 PR1)."""
        return await self._backend_client.create_memory(content)

    @diagnose("delete_memory")
    async def delete_memory(self, memory_id: str) -> bool:
        """Delete a ChatGPT memory by ID. Delegated to BackendClient (Phase 5 PR1)."""
        return await self._backend_client.delete_memory(memory_id)

    @diagnose("delete_project")
    async def delete_project(self, project_id: str) -> dict:
        """Delete a ChatGPT project by ID. Delegated to BackendClient (Phase 5 PR1)."""
        return await self._backend_client.delete_project(project_id)

    # ── Custom GPT Navigation ─────────────────────────────────

    async def _navigate_scoped_page(self, url: str) -> None:
        """Wait for an editable composer on the requested route, not a timer."""
        from .dom_wait import wait_dom
        from urllib.parse import urlsplit
        target=urlsplit(url)
        if target.scheme!="https" or target.netloc!="chatgpt.com":
            raise ValueError("Invalid scoped navigation origin")
        expected=json.dumps(target.path.rstrip("/"))
        editor=visible_editor(json.dumps(COMPOSER_SELECTOR+", "+COMPOSER_FALLBACK_SELECTOR))
        route=("location.origin==='https://chatgpt.com'&&"
               "location.pathname.replace(/\\/$/,'')==="+expected)
        ready=("()=>{const e="+editor+";return "+route+
               "&&!!e&&(e.isContentEditable||e.tagName==='TEXTAREA')"
               "&&!e.matches(':disabled,[aria-disabled=true],[readonly]')"
               "&&!document.querySelector('[data-testid=stop-button],#challenge-form,#cf-challenge-running')"
               "&&!(e.value||e.textContent||'').trim()"
               "&&!document.querySelector('[data-message-author-role=user],[data-message-author-role=assistant]');}")
        if await self._js_strict("("+ready+")()",timeout=3) is True:
            return
        old=await self._js_strict("performance.timeOrigin",timeout=3)
        nav=await self._cdp("Page.navigate",{"url":url},_retry=False)
        if "error" in nav or nav.get("result",{}).get("errorText"):
            raise RuntimeError("Browser navigation failed")
        predicate="()=>performance.timeOrigin!=="+json.dumps(old)+"&&("+ready+")()"
        if not await wait_dom(self,predicate,timeout=20):
            raise RuntimeError("Scoped page composer did not verify")

    async def navigate_gpt(self, gizmo_id: str) -> None:
        """Navigate to a Custom GPT, verifying origin, route and composer."""
        await self._navigate_scoped_page(f"https://chatgpt.com/g/{gizmo_id}")
        self._current_conv_id = None

    @diagnose("list_gpts")
    async def list_gpts(self) -> list[dict]:
        """List Custom GPTs (non-project gizmos). Delegated to BackendClient (Phase 5 PR1)."""
        return await self._backend_client.list_gpts()

    # ── Project Files ─────────────────────────────────────────

    @diagnose("get_project_files")
    async def get_project_files(self, project_id: str) -> list[dict]:
        """List files attached to a ChatGPT project. Delegated to BackendClient (Phase 5 PR1)."""
        return await self._backend_client.get_project_files(project_id)

    # ── Token Management ──────────────────────────────────────

    async def ensure_token(self) -> str:
        """Ensure a non-stale access token, refreshing if empty OR older than TTL.

        Delegated to BackendClient (Phase 5 PR1 extraction)."""
        return await self._backend_client.ensure_token()

    # ── Lifecycle ─────────────────────────────────────────────

    async def close(self) -> None:
        # Stop the background reader first
        if self._reader_task and not self._reader_task.done():
            self._reader_task.cancel()
            try:
                await asyncio.wait_for(self._reader_task, timeout=2)
            except (TimeoutError, asyncio.CancelledError):
                pass
        self._reader_task = None
        # Stop the heartbeat lease task and clear our registry entry so a
        # future restart of THIS instance creates fresh rather than reclaiming
        # a tab we just closed.
        if self._heartbeat_task and not self._heartbeat_task.done():
            self._heartbeat_task.cancel()
            try:
                await asyncio.wait_for(self._heartbeat_task, timeout=2)
            except (TimeoutError, asyncio.CancelledError):
                pass
        self._heartbeat_task = None
        if self._tab_registry:
            try:
                # Only clear if the entry still belongs to us. If we crashed
                # earlier, went stale, and another process reclaimed our
                # instance's entry, unconditional clear would delete THEIR lease.
                self._tab_registry.clear_if_owner(self._target_id)
            except Exception as e:
                logger.debug("Tab registry clear failed: %s", e)
        # Fail any pending futures so callers don't hang
        for mid, fut in list(self._pending.items()):
            if not fut.done():
                fut.cancel()
        self._pending.clear()
        if self._ws:
            await self._ws.close()
            self._ws = None
        # Only close the attached tab if WE created it. An adopted tab
        # (Chrome's launch tab, a leftover from a prior run, or a tab the
        # user opened) is left alone — closing it would accumulate negative
        # side-effects (killing a tab the user expects to stay open).
        if self._target_id and self._owns_target:
            try:
                await self._browser_cdp("Target.closeTarget", {"targetId": self._target_id})
                logger.info("Closed owned tab: %s", self._target_id)
            except Exception as e:
                logger.debug("Could not close owned tab %s: %s", self._target_id, e)
        elif self._target_id and not self._owns_target:
            logger.info("Leaving adopted tab open: %s", self._target_id)
        self._target_id = None
        self._owns_target = False
        if hasattr(self, "_browser_connection"):
            await self._browser_connection.close()
        logger.info("CDP driver closed")

    async def recover_auth(self) -> bool:
        """Probe whether the ChatGPT session is valid again, and if so reset
        the AUTH_EXPIRED breaker.

        Delegated to BackendClient (Phase 5 PR1 extraction). The 401
        AUTH_EXPIRED trip/reset semantics are preserved exactly.
        """
        return await self._backend_client.recover_auth()

    @property
    def is_connected(self) -> bool:
        return self._ws is not None and self._ws.state.name == "OPEN"

    # PR3/5: read-only owned-target state for the lock resolver + observability.
    # Backs ``has_owned_target``, which the resolver uses to decide per-target
    # vs port-wide locking in parallel mode. Mirrors the close() guard at
    # :1535 — "a driver that adopted a tab never closes a tab it didn't open."
    @property
    def target_id(self) -> str | None:
        """The owned tab's CDP targetId, or None if none owned/adopted."""
        return self._target_id

    @property
    def owns_target(self) -> bool:
        """True iff this driver created its target (owned mode), not adopted."""
        return self._owns_target

    @property
    def has_owned_target(self) -> bool:
        """True iff the driver holds a dedicated owned tab target.

        The condition the parallel-tabs lock resolver checks before granting a
        per-target lock: ``tab_mode == "owned"`` AND ``_owns_target`` AND a
        non-empty ``_target_id``.
        """
        return self.tab_mode == "owned" and self._owns_target and bool(self._target_id)

    def _assert_owned_tab_required(self) -> None:
        """Fail-closed owned-tab enforcement for parallel mode.

        Raises ``OwnedTabRequiredError`` if ``parallel_tabs`` is on but the
        driver has no owned target. Called at the top of ``send_and_stream``
        as belt-and-suspenders (the resolver/drift guard at the lock site is
        the primary gate). Surfaces as REST 503 / MCP isError=True.
        """
        if self._parallel_tabs and not self.has_owned_target:
            raise OwnedTabRequiredError(
                "parallel_tabs=true requires an owned tab target, but the "
                f"driver has none (tab_mode={self.tab_mode!r}, "
                f"owns_target={self._owns_target}, "
                f"target_id={self._target_id!r})"
            )

    def _assert_reconnect_target_stable(self, pre_target_id: str | None) -> None:
        """Reconnect drift guard (PR4): raise if the owned target changed.

        Called after a successful reconnect. In parallel mode, a reconnect that
        ends on a DIFFERENT target than it started means any in-flight mutation
        holding the old target's lock no longer names the active tab. Fail
        retryably so the caller re-resolves and re-locks. Factored as a method
        so the guard is unit-testable without driving the full WS chain.
        """
        if (
            self._parallel_tabs
            and pre_target_id is not None
            and self._target_id is not None
            and self._target_id != pre_target_id
        ):
            raise OwnedTabRequiredError(
                f"Owned target changed during reconnect "
                f"({pre_target_id} -> {self._target_id}); retry the mutation "
                f"so it re-resolves the lock key"
            )
