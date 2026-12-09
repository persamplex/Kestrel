"""OpenAI-compatible API server.

Endpoints:
  POST /v1/chat/completions  — chat (streaming + non-streaming)
  GET  /v1/models            — model catalog
  GET  /v1/projects          — ChatGPT projects
  GET  /health               — health + Chrome status
"""

from __future__ import annotations

import os
import hashlib
import contextvars
from contextlib import AsyncExitStack
import asyncio
import hmac
import json
import logging
import time
import uuid

from aiohttp import web
from .kestrel import Runtime, QueueDeadline, queue_slot, mark, active_trace, audit_event
from .stage_deadline import StageDeadline, stage_deadline

from .breakers import BreakerKind, BreakerRegistry, CircuitOpenError
from .cdp_driver import (
    AuthExpiredError,
    CDPDriver,
    GenerationStuckError,
    RateLimitError,
    is_rate_limited_text,
)
from .config import Config
from .cross_process_lock import LockAcquisitionError
from .lock_resolver import MutationLock, OwnedTabRequiredError, resolve_mutation_lock


logger = logging.getLogger(__name__)

SHADOW_MODEL = "gpt_shadow"

# Model mapping: user-facing names → ChatGPT web slugs
MODEL_MAP = {
    "gpt-5.5": "gpt-5-5",
    "gpt-5.5-thinking": "gpt-5-5-thinking",
    "gpt-5.3": "gpt-5-3",
    "gpt-5.2": "gpt-5-2",
    "gpt-5.1": "gpt-5-1",
    "gpt-5": "gpt-5",
    "gpt-5-mini": "gpt-5-mini",
    "gpt-5.3-mini": "gpt-5-3-mini",
    "auto": "auto",
    SHADOW_MODEL: "auto",
    # Legacy aliases
    "gpt-4o": "auto",
    "gpt-4": "gpt-5",
    "gpt-3.5-turbo": "gpt-5-mini",
}


class APIServer:
    """OpenAI-compatible API backed by CDP automation."""

    def __init__(
        self, config: Config, driver: CDPDriver, breakers: BreakerRegistry | None = None,
        *, internal_worker=False, rate_guard=None, failed_requests=None, foreground_gate=None,
    ) -> None:
        self._config = config
        self._driver = driver
        self._cdp_port = config.chrome.cdp_port
        self._parallel_tabs = config.chatgpt.parallel_tabs
        self._temporary_default = os.getenv("W2A_TEMPORARY_CHAT", "").lower() in {"1","true","yes"}
        self._using_temporary = False
        self._failed_requests = {} if failed_requests is None else failed_requests
        self._rate_guard = rate_guard
        self._foreground_gate = foreground_gate
        self._internal_worker = internal_worker
        self._request_queue = asyncio.Lock()
        self._warm_task = None
        from .warm_state import WarmState
        self._warm_state = WarmState()
        self._warm_enabled = not internal_worker and os.getenv("W2A_WARM_SHADOW", "0") == "1"

        from .recovery_manager import RecoveryManager
        self._recovery = RecoveryManager(driver)
        self._request_count = 0
        self._successful_responses = 0
        # Health telemetry (event-derived, not polled). These are the only
        # fields that make sense to cache: they mark WHEN something happened,
        # not whether something is alive right now (that's computed live in
        # _handle_health). Without last_successful_send_at, a zombie process
        # that never connected (cdp_connected=false, requests_served=0) looks
        # identical to a freshly-started healthy one — both report "waiting".
        self._started_at = time.time()
        self._last_error: str | None = None
        self._last_successful_send_at: float | None = None
        # Non-rate-limit breaker registry (Phase 4). Injected by Service so the
        # REST process shares one registry across Chrome + driver + server.
        # Default-constructed for back-compat with tests that don't pass one.
        self._breakers = breakers or BreakerRegistry()
        # Track last conversation for multi-turn continuity
        self._last_conv_id: str | None = None
        self._last_project_id: str | None = None

        self._kestrel = Runtime(self._check_auth)
        from .rest_driver_queue import RestDriverQueue
        queue_enabled = "0" if internal_worker else os.getenv("KESTREL_ASYNC_DRIVER_QUEUE", "0")
        if queue_enabled not in ("0", "1", "pool"):
            raise ValueError("KESTREL_ASYNC_DRIVER_QUEUE must be 0, 1 or pool")
        if queue_enabled == "pool":
            from .rest_owned_pool import RestOwnedPool
            self._async_queue = RestOwnedPool(self)
            self._warm_enabled = False
        else:
            self._async_queue = RestDriverQueue(self._kestrel) if queue_enabled == "1" else None
        self.app = web.Application(client_max_size=10 * 1024 * 1024, middlewares=[self._kestrel.middleware])
        self.app.on_response_prepare.append(self._kestrel.headers)
        self.app.router.add_get("/metrics", self._kestrel.metrics)
        chat_handler = self._dispatch_chat if self._async_queue else self._handle_chat
        self.app.router.add_post("/v1/chat/completions", chat_handler)
        self.app.router.add_post("/chat/completions", chat_handler)
        self.app.router.add_post("/v1/responses", self._handle_responses)
        if queue_enabled == "pool":
            self.app.router.add_post("/v1/conversations/prepare", self._async_queue.prepare_conversation)
        if self._async_queue:
            self.app.cleanup_ctx.append(self._async_queue.lifecycle)
        self.app.router.add_get("/v1/models", self._handle_models)
        self.app.router.add_get("/v1/models/{model}", self._handle_model)
        self.app.router.add_get("/live", self._handle_live)
        self.app.router.add_get("/ready", self._handle_ready)
        self.app.router.add_get("/v1/projects", self._handle_projects)
        self.app.router.add_get("/health", self._handle_health)
        self.app.router.add_get("/", self._handle_health)
        self.app.on_cleanup.append(self._stop_warm_task)
        if self._warm_enabled and os.getenv("W2A_STARTUP_WARM_SHADOW","0")=="1":
            self.app.on_startup.append(self._start_warm_task)

    async def _start_warm_task(self, app):
        self._schedule_warm_shadow("instant", self._request_count)

    async def _stop_warm_task(self, app):
        if self._warm_task is not None:
            self._warm_task.cancel()
            await asyncio.gather(self._warm_task, return_exceptions=True)

    def _schedule_warm_shadow(self, effort, request_number):
        if not self._warm_enabled or self._parallel_tabs:
            return
        if self._request_count != request_number:
            return
        if self._warm_task is not None and not self._warm_task.done():
            return
        context = contextvars.copy_context()
        context.run(active_trace.set, None)
        self._warm_task = asyncio.create_task(self._warm_shadow(effort, request_number), context=context)

    async def _warm_shadow(self, effort, request_number):
        # Warm only a blank private view, never generate/send a message.
        # Lock order matches the normal REST request path.
        try:
            async with self._request_queue:
                if self._request_count != request_number:
                    logger.info("Warm shadow skipped: newer request")
                    return
                async with MutationLock(self._cdp_port, None):
                    await self._prepare_warm_shadow(effort, request_number)
        except Exception as exc:
            logger.info("Warm shadow preparation skipped: %s",type(exc).__name__)

    async def _prepare_warm_shadow(self, effort, request_number):
        if self._request_count != request_number or self._recovery.dirty or self._breakers.first_open() is not None:
            logger.info("Warm shadow skipped: recovery or circuit breaker")
            return
        from .spa_navigation import navigate_fresh, archived_draft, matching_draft_predicate
        from .model_modes import UI
        from .dom_wait import wait_dom
        started = time.monotonic()
        # A terminal response may arrive slightly ahead of the UI's
        # transition to idle. Never navigate away from active generation.
        if not await wait_dom(self._driver,
            "()=>!document.querySelector('[data-testid=stop-button]')",5):
            logger.info("Warm shadow skipped: generation still active")
            return
        # Only warm a signed-in, idle UI with an empty composer. Never
        # navigate a verification screen, active generation or unsent draft.
        from .selectors import selectors, visible_editor
        editor=visible_editor(json.dumps(selectors()["composer"]["editor"]+", "+selectors()["composer"]["fallback"]))
        safe="(()=>{const e="+editor+";return location.origin==='https://chatgpt.com'&&!!document.querySelector('button[aria-label=\"Select ChatGPT model\"]')&&!!e&&!(e.value||e.textContent||'').trim()&&!document.querySelector('[data-testid=stop-button]');})()"
        if await self._driver._js_strict(safe,timeout=3) is not True:
            # At startup the dedicated profile may restore the exact archived
            # temporary draft. Only the existing guarded SPA path can clear it.
            saved=archived_draft()
            document=await self._driver._js_strict("performance.timeOrigin",timeout=3) if saved else None
            if (not saved or not isinstance(document,(int,float)) or
                await self._driver._js_strict("("+matching_draft_predicate(document,saved)+")()",timeout=3) is not True):
                logger.info("Warm shadow skipped: UI not safe to prepare")
                return
        self._warm_state.invalidate()
        # On this profile the New chat UI opens a normal-chat draft.
        # Prefer direct ordinary navigation, off the request path, to avoid it.
        prefer_full=os.getenv("W2A_WARM_FULL_NAVIGATION","0")=="1"
        if prefer_full or not await navigate_fresh(self._driver, True):
            if await self._driver._js_strict(safe,timeout=3) is not True:
                logger.info("Warm shadow skipped: UI not safe after SPA attempt")
                return
            logger.info("V10 warm fallback: preparing full navigation before next request")
            await self._driver.navigate_new_chat(temporary=True,force_full=True)
        # A warm token authorizes navigation reuse ONLY. If an API request
        # arrived during preparation, don't hold the queue for redundant
        # model/privacy menu checks: the actual request always checks both.
        if self._request_count==request_number:
            controls=UI(self._driver)
            await controls.set_effort(effort)
            await controls.unpersonalized()
        else:
            logger.info("Warm navigation ready; queued request will verify model/privacy")
        await self._warm_state.record(self._driver,effort)
        if self._warm_state.view is not None:
            logger.info("Warm shadow view prepared in %.3fs",time.monotonic()-started)
        else:
            logger.info("Warm shadow skipped: final blank verification failed")

    # ── Auth ──────────────────────────────────────────────────

    def _check_auth(self, request: web.Request) -> web.Response | None:
        """Check API key if configured. Returns error response or None."""
        keys = self._config.server.api_keys
        require_api_key = self._config.server.require_api_key
        if not keys and not require_api_key:
            return None
        auth = request.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            key = auth[7:]
        elif not require_api_key:
            key = request.query.get("key", "")
        else:
            key = ""
        if not key or not any(
            hmac.compare_digest(key.encode("utf-8"), value.encode("utf-8"))
            for value in keys
        ):
            return web.json_response(
                {"error": {"message": "Invalid API key", "type": "invalid_request_error","param":None,"code":"invalid_api_key"}},
                status=401,
            )
        return None

    # ── Handlers ──────────────────────────────────────────────

    async def _handle_health(self, request: web.Request) -> web.Response:
        """Honest health endpoint — observes current reality, not a stale mirror.

        The old version returned ``"waiting"`` when CDP was disconnected, which
        is indistinguishable from "freshly started, connecting now" — a zombie
        process (HTTP listener up, CDP never connected) reported the same
        status as a healthy one. This version distinguishes four states:

        - ``starting``: listener up, driver not yet connected, never served
        - ``healthy``: Chrome alive AND driver connected
        - ``degraded``: Chrome alive but driver disconnected (zombie/recovering)
        - ``broken``: Chrome itself unreachable

        Live fields (chrome_running, driver_connected) are computed fresh on
        each call — /health is infrequent (supervisor poll), and cached state
        would lag reality. Event-derived fields (started_at, last_error,
        last_successful_send_at, requests_served) are tracked on the instance.
        """
        if (err := self._check_auth(request)) is not None:
            return err

        import urllib.request

        driver_connected = bool(getattr(self._driver, "is_connected", False))

        # Chrome liveness: cheap HTTP GET to /json/version. If Chrome is dead,
        # this fails fast (connection refused). Run synchronously — /health is
        # infrequent and the call is sub-millisecond on loopback.
        chrome_running = False
        try:
            loop = asyncio.get_event_loop()

            def _probe():
                try:
                    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                    with opener.open(
                        f"http://127.0.0.1:{self._cdp_port}/json/version", timeout=2
                    ) as r:
                        return r.status == 200
                except Exception:
                    return False

            chrome_running = await loop.run_in_executor(None, _probe)
        except Exception:
            chrome_running = False

        # Status logic — zombie case (Chrome up, driver dead) is "degraded",
        # never "ok"/"waiting". The old "waiting" non-answer is gone.
        if not chrome_running:
            status = "broken"
        elif not driver_connected:
            status = "degraded"
        elif self._last_successful_send_at is None:
            status = "starting"
        else:
            status = "healthy"

        # An open breaker can only DOWNGRADE starting|healthy -> degraded. It
        # must never override "broken" (Chrome down is a harder failure than a
        # tripped circuit) and never force "broken" — auth_required is serious,
        # but "broken" invites a destructive supervisor restart, while
        # "degraded" correctly signals "up but refusing some/all traffic". A
        # disconnect-degraded stays degraded (not worse).
        if status in ("starting", "healthy") and self._breakers.first_open() is not None:
            status = "degraded"

        # Current-state summary, distinct from the historical/latching last_error.
        open_kinds = [k.value for k in BreakerKind if self._breakers.is_open(k)]

        pool_status = self._async_queue.health() if hasattr(self._async_queue, "health") else None
        if pool_status is not None and (not pool_status["ready"] or pool_status.get("capacity_degraded")) and status in ("starting", "healthy"):
            status = "degraded"
        return web.json_response(
            {
                "status": status,
                "chrome_running": chrome_running,
                "cdp_connected": driver_connected,
                "driver_connected": driver_connected,
                "requests_served": self._request_count,
                "successful_responses": self._successful_responses,
                "ready": bool(chrome_running and driver_connected and not open_kinds
                              and (pool_status is None or pool_status["ready"])),
                **({"pool": pool_status} if pool_status is not None else {}),
                "verified_response": self._last_successful_send_at is not None,
                "started_at": self._started_at,
                "last_successful_send_at": self._last_successful_send_at,
                "last_error": self._last_error,
                "open_breakers": open_kinds,
                "breakers": self._breakers.snapshot(),
            }
        )

    async def _handle_models(self, request: web.Request) -> web.Response:
        if err := self._check_auth(request):
            return err
        from .model_modes import MODEL_IDS
        return web.json_response({"object":"list","data":[
            {"id":m,"object":"model","created":1700000000,"owned_by":"chatgpt-web"}
            for m in MODEL_IDS]})

    async def _handle_live(self, request):
        if err:=self._check_auth(request):
            return err
        return web.json_response({"live":True})

    async def _handle_ready(self, request):
        if err:=self._check_auth(request):
            return err
        ready=bool(self._driver.is_connected and self._breakers.first_open() is None
                   and (not hasattr(self._async_queue,"is_ready") or self._async_queue.is_ready()))
        pool=self._async_queue.health() if hasattr(self._async_queue,"health") else None
        new_ready=ready and (pool is None or pool.get("ready_for_new_chat",ready))
        accepting=bool(self._driver.is_connected and self._breakers.first_open() is None and (pool is None or pool.get("accepting_requests",ready)) and self._kestrel.inflight<self._kestrel.limit)
        return web.json_response({"ready":new_ready,"accepting_requests":accepting,
                                  "ready_for_new_chat":new_ready},status=200 if accepting and new_ready else 503)

    async def _handle_model(self, request):
        if err:=self._check_auth(request):
            return err
        from .model_modes import MODEL_IDS
        model=next((m for m in MODEL_IDS if m.lower()==request.match_info["model"].lower()),None)
        if model is None:
            return web.json_response({"error":{"message":"Model not found","type":"invalid_request_error","param":"model","code":"model_not_found"}},status=404)
        return web.json_response({"id":model,"object":"model","created":1700000000,"owned_by":"chatgpt-web"})

    async def _handle_projects(self, request: web.Request) -> web.Response:
        if err := self._check_auth(request):
            return err
        try:
            projects = await self._driver.get_projects()
        except Exception as e:
            logger.error("Failed to get projects: %s", e)
            return self._error_response(e)
        return web.json_response({"object": "list", "data": projects})

    async def _dispatch_chat(self, request: web.Request) -> web.Response:
        return await self._async_queue.handle(request, self._handle_chat)

    async def _handle_responses(self, request: web.Request) -> web.StreamResponse:
        from . import json_bridge, responses_adapter
        if error := self._check_auth(request):
            return error
        if not json_bridge.enabled():
            return web.json_response({"error": {"type": "server_error", "code": "bridge_disabled",
                                                 "message": "Responses requires the JSON bridge"}}, status=503)
        try:
            request[responses_adapter.REQUEST_BODY] = responses_adapter.chat_body(
                await request.json(loads=json_bridge.strict_loads))
        except json_bridge.MessageError as exc:
            return json_bridge.invalid(exc.message, exc.param, exc.code)
        except (ValueError, TypeError, RecursionError):
            return json_bridge.invalid("Invalid Responses request JSON", "input", "invalid_json")
        handler = self._dispatch_chat if self._async_queue else self._handle_chat
        return await handler(request)

    async def _handle_chat(self, request: web.Request) -> web.Response:
        if err := self._check_auth(request):
            return err

        self._request_count += 1
        request_number = self._request_count

        from . import json_bridge
        try:
            from .responses_adapter import load_chat
            body = await load_chat(request)
        except (ValueError,TypeError,RecursionError):
            audit_event("validation",outcome="invalid_json")
            return web.json_response(
                {"error": {"message": "Invalid JSON", "type": "invalid_request_error","code":"invalid_json"}},
                status=400,
            )

        if not isinstance(body, dict):
            return web.json_response({"error":{"message":"Request body must be an object","type":"invalid_request_error"}}, status=400)
        from .api_contract import validate_chat
        if (error := validate_chat(body)) is not None:
            return error
        messages = body.get("messages", [])
        if not isinstance(messages, list) or not all(isinstance(m, dict) for m in messages):
            return web.json_response({"error":{"message":"messages must be an array of objects","type":"invalid_request_error"}},status=400)
        if not isinstance(body.get("stream", False), bool):
            return web.json_response({"error":{"message":"stream must be boolean","type":"invalid_request_error"}},status=400)
        if body.get("metadata") is not None and not isinstance(body["metadata"], dict):
            return web.json_response({"error":{"message":"metadata must be an object","type":"invalid_request_error"}},status=400)
        if not messages:
            return web.json_response(
                {"error": {"message": "No messages provided", "type": "invalid_request_error"}},
                status=400,
            )

        from .model_modes import resolve_mode, ID_RE, UI
        stream = body.get("stream", False)
        temporary = body.get("temporary_chat", self._temporary_default)
        if not isinstance(temporary, bool):
            return web.json_response({"error":{"message":"temporary_chat must be boolean"}},status=400)
        try:
            model, shadow, effort = resolve_mode(body.get("model", self._config.chatgpt.default_model), temporary)
        except ValueError as exc:
            return web.json_response({"error":{"message":str(exc)}},status=400)
        temporary = shadow
        project_id = (body.get("project_id") or body.get("gizmo_id")
            or (body.get("metadata", {}) or {}).get("project_id")
            or (None if shadow else self._config.chatgpt.default_project_id))
        history_match = request.get("kestrel_history_match")
        conversation_id = history_match[0] if history_match else body.get("conversation_id")
        if conversation_id is not None and (not isinstance(conversation_id,str) or not ID_RE.fullmatch(conversation_id)):
            return web.json_response({"error":{"message":"conversation_id must be a UUID, not a URL"}},status=400)
        if conversation_id is not None:conversation_id=conversation_id.lower()
        if temporary and (conversation_id or project_id):
            return web.json_response({"error":{"message":"Shadow cannot continue a saved conversation or project"}},status=400)
        if "conversation_url" in body:
            return web.json_response({"error":{"message":"Use conversation_id, not conversation_url"}},status=400)

        bridge=json_bridge.enabled()
        # The protocol bridge preserves the complete supplied message history
        # and tool descriptions as JSON instead of flattening tool turns.
        system_parts = []
        conversation_lines = []
        user_msg_count = 0

        if not bridge:
            for msg in messages:
                role = msg.get("role", "")
                content = msg.get("content", "")
                if isinstance(content, list):
                    content = "\n".join(
                        p.get("text", "") if isinstance(p, dict) else str(p) for p in content
                    )
                else:
                    content = str(content)

                if role in ("system","developer"):
                    system_parts.append(content)
                elif role == "user":
                    conversation_lines.append(f"[User]\n{content}")
                    user_msg_count += 1
                elif role == "assistant":
                    conversation_lines.append(f"[Assistant]\n{content}")

        # Do not silently drop prior messages. The request size and composer
        # deadlines bound the supported text-only input path.

        # Verify at least one user message exists
        if user_msg_count == 0 and not bridge:
            return web.json_response(
                {"error": {"message": "No user message", "type": "invalid_request_error"}},
                status=400,
            )

        # Compose final text
        prefix = ""
        if system_parts:
            prefix = "[System Instructions]\n" + "\n".join(system_parts) + "\n\n"
        full_text = prefix + "\n".join(conversation_lines)
        if bridge:
            from .literal_composer import enabled as literal_enabled
            literal=literal_enabled()
            try:
                prompt_body = body
                previous_tool_calls = None
                if history_match:
                    _, start = history_match
                    suffix=messages[start:]
                    if request.get("kestrel_context_refresh"):
                        from .conversation_affinity import ConversationHistory
                        # Forward the new leading caller context, never the
                        # historical turns or old tool outputs a second time.
                        suffix=[*messages[:ConversationHistory.leading_context(messages)],*suffix]
                    prompt_body = {**body, "messages": suffix}
                    if any(m["role"] == "tool" for m in messages[start:]):
                        normalized, _ = json_bridge.normalize_messages(messages[start - 1:start])
                        previous_tool_calls = normalized[0].get("tool_calls")
                if request.get("kestrel_completed_turn_recovery"):
                    if not history_match or history_match[1]!=len(messages) or json_bridge.uses_plain_text(body):
                        return json_bridge.invalid("Completed-turn recovery requires an exact JSON bridge history","messages")
                    full_text=json_bridge.encode_prompt(json_bridge.completed_turn_recovery_prompt(body),literal=literal)
                else:
                    full_text = json_bridge.prompt(prompt_body, model, continuation=bool(history_match),
                                                   previous_tool_calls=previous_tool_calls,
                                                   tool_catalog_reference=request.get("kestrel_tool_catalog_reference"),
                                                   literal=literal,context_refresh=bool(request.get("kestrel_context_refresh")))
                json_bridge.check_prompt_budget(full_text,literal=literal)
            except json_bridge.PromptTooLarge as exc:
                return self._error_response(exc)
            except (ValueError,TypeError,UnicodeError,RecursionError):
                return json_bridge.invalid("Request cannot be encoded as bounded JSON","messages")

        model_slug = "gpt-6.2-thinking" if effort != "instant" else "gpt-6.2"
        response_model = model
        timeout = None if self._internal_worker else self._config.server.request_timeout

        logger.info(
            "Request #%d: model=%s->%s continuing=%s project_selected=%s stream=%s message_chars=%d",
            self._request_count,
            model,
            model_slug,
            bool(conversation_id),
            bool(project_id),
            stream,
            len(full_text),
        )

        fingerprint = hashlib.sha256(json.dumps(
            [request.headers.get("Authorization", ""), model, conversation_id, project_id, temporary, full_text],
            ensure_ascii=False, separators=(",", ":")
        ).encode()).digest()

        # Serialize — cross-process lock so MCP + REST don't corrupt each other
        try:
            # Circuit-open fail-fast (Phase 4 PR2): refuse before touching Chrome
            # if a breaker is open. Placed inside the try so it flows through
            # the except below → _error_response + _last_error, consistent with
            # every other failure path. Checked before acquiring the lock so a
            # process that already knows it will refuse doesn't block on the
            # browser lock. If AUTH_EXPIRED is open, probes auth recovery first
            # (the user may have logged back in).
            await self._check_circuit_or_recover()

            # PR4/5: per-target lock in parallel mode (port-wide otherwise).
            # Resolver raises OwnedTabRequiredError (→ 503) if parallel mode
            # has no owned target rather than silently degrading to the port
            # lock (split-brain guard). When parallel mode is OFF, skip the
            # resolver entirely and use the cached port — preserves the exact
            # legacy path (the resolver would read driver.port, which is the
            # same value but needlessly couples the legacy path to the driver).
            if self._parallel_tabs:
                _port, _key = resolve_mutation_lock(self._driver, True)
            else:
                _port, _key = self._cdp_port, None
            queued_at=time.monotonic()
            mark("queue_enter")
            queue_seconds = self._kestrel.queue_seconds
            if self._async_queue or self._internal_worker:
                trace = active_trace.get()
                if trace is not None:
                    # Owned-pool acquisition has its own bounded deadline.
                    # Do not charge it again against the local queue budget.
                    marks = trace["marks"]
                    local_start = marks.get("pool_acquire_end", marks["queue_enter"]) if self._internal_worker else marks["queue_enter"]
                    queue_seconds -= time.monotonic() - local_start
                if queue_seconds <= 0:
                    mark("queue_expired")
                    raise QueueDeadline("Local request queue deadline exceeded; message not submitted")
            async with queue_slot(self._request_queue, queue_seconds):
                mark("local_lock")
                async with MutationLock(_port, _key):
                    mark("lock_acquired")
                    logger.info("API queue wait %.3fs",time.monotonic()-queued_at)
                    # Drift guard (parallel mode only): if the owned target changed
                    # while we waited for the lock, the key we hold no longer names
                    # the active tab. Fail retryably instead of mutating under a
                    # stale key.
                    if self._parallel_tabs:
                        _, _current_key = resolve_mutation_lock(self._driver, True)
                        if _current_key != _key:
                            raise OwnedTabRequiredError(
                                "owned target changed while waiting for mutation lock"
                            )
                    # Second circuit-open check, now that we hold the lock. A
                    # concurrent request may have tripped a breaker while we were
                    # waiting. Without this, we'd drive Chrome despite the process
                    # already knowing the circuit is open.
                    await self._check_circuit_or_recover()

                    now = time.monotonic()
                    for key in [k for k,v in self._failed_requests.items() if (v["expires"] if isinstance(v,dict) else v) <= now]:
                        self._failed_requests.pop(key, None)
                    if fingerprint in self._failed_requests:
                        prior=self._failed_requests[fingerprint]
                        prior=prior if isinstance(prior,dict) else {"expires":prior,"code":"unknown"}
                        code=prior["code"]
                        remaining=max(1,int(prior["expires"]-now)+1)
                        audit_event("duplicate_blocked",original_error_code=code,original_request_id=prior.get("request_id"),remaining_seconds=remaining)
                        logger.warning("Repeated failed request blocked before browser interaction; original_error=%s",code)
                        return web.json_response({"error": {"message": "Duplicate of a recently failed request (original error: "+code+")",
                            "type": "invalid_request_error", "code": "duplicate_failed_request","param":None,
                            "original_error_code":code,"original_request_id":prior.get("request_id"),"remaining_seconds":remaining}},
                            status=422, headers={"x-should-retry":"false"})
                    submission_started=False
                    try:
                        async with AsyncExitStack() as ui_stack:
                            # No implicit conversation sharing between API requests.
                            mark("recovery_start")
                            async with stage_deadline("recovery",15):
                                await self._recovery.prepare()
                            mark("recovery_end")
                            # Acquire the verified UI lease before navigation, after
                            # transport recovery (which may replace the CDP socket).
                            if self._foreground_gate:
                                await ui_stack.enter_async_context(self._foreground_gate.scope(self._driver))
                            mark("navigation_start")
                            nav_started = time.monotonic()
                            async with stage_deadline("navigation",55 if conversation_id else 35):
                                init_cid = getattr(self, "_init_warm_conv", None)
                                self._init_warm_conv = None
                                if init_cid and not temporary and not conversation_id and not project_id:
                                    if not self._driver._is_url_at_conversation(await self._driver._js_strict("location.href"),init_cid):
                                        raise RuntimeError("Warmup conversation route changed")
                                    self._driver._current_conv_id=init_cid
                                    audit_event("warmup_reused",conversation_id=init_cid)
                                elif temporary:
                                    if not await self._warm_state.consume(self._driver,effort):
                                        await self._driver.navigate_new_chat(temporary=True)
                                    else:
                                        logger.info("Smart warm view validated; navigation reused")
                                elif conversation_id:
                                    self._warm_state.invalidate()
                                    if self._foreground_gate:
                                        async with self._foreground_gate.navigation_scope(self._driver,conversation_id):
                                            await self._driver.navigate_conversation(conversation_id)
                                    else:
                                        await self._driver.navigate_conversation(conversation_id)
                                else:
                                    self._warm_state.invalidate()
                                    await self._driver.navigate_new_chat(gizmo_id=project_id)
                                    self._last_project_id = project_id

                            mark("navigation_end")
                            audit_event("browser_navigation", outcome="ready",
                                        mode="temporary" if temporary else
                                        "continuation" if conversation_id else "new")
                            logger.info("Pre-send navigation %.3fs",time.monotonic()-nav_started)
                            self._using_temporary = temporary
                            controls = UI(self._driver)
                            mark("validation_start")
                            mode_started = time.monotonic()
                            async with stage_deadline("validation",20):
                                await controls.set_effort(effort)
                                mark("model_validation_end")
                                if temporary:
                                    await controls.unpersonalized()
                            mark("validation_end")
                            logger.info("Pre-send mode/privacy %.3fs",time.monotonic()-mode_started)
                            if conversation_id:
                                url = await self._driver._js_strict("location.href")
                                if not self._driver._is_url_at_conversation(url, conversation_id):
                                    raise RuntimeError("Requested conversation not confirmed")
                            successful_before = self._last_successful_send_at
                            submission_started=True
                            if bridge:
                                response=await self._bridge_response(request,response_model,full_text,timeout,body)
                            elif stream:
                                response = await self._stream_response(request, response_model, full_text, timeout)
                            else:
                                response = await self._full_response(request, response_model, full_text, timeout)
                            if not response.get("send_failed", False):
                                if (temporary and response.status == 200 and
                                    self._last_successful_send_at != successful_before):
                                    self._schedule_warm_shadow(effort, request_number)
                                return response
                    except (Exception, asyncio.CancelledError) as exc:
                        self._warm_state.invalidate()
                        from .model_modes import ModeUnavailable
                        if submission_started or not isinstance(exc,ModeUnavailable):
                            self._recovery.mark_failed(exc)
                            from .json_bridge import BridgeError
                            if (active_trace.get() or {}).get("marks", {}).get("send_attempt") is not None or isinstance(exc,BridgeError):
                                self._remember_failed(fingerprint,exc)
                        raise
                    self._recovery.mark_failed(RuntimeError("stream failed"))
                    if (active_trace.get() or {}).get("marks", {}).get("send_attempt") is not None or (active_trace.get() or {}).get("bridge_stream_error",{}).get("error_code")=="invalid_model_json":
                        self._remember_failed(fingerprint)
                    return response

        except Exception as e:
            if bridge:
                # Log source locations without including prompt text or exception payloads.
                import traceback
                frames=traceback.extract_tb(e.__traceback__)
                logger.warning("JSON bridge request failed type=%s request_id=%s stack=%s",type(e).__name__,
                               (active_trace.get() or {}).get("id"),
                               " > ".join(f"{frame.filename.rsplit('/',1)[-1]}:{frame.lineno}:{frame.name}" for frame in frames))
                self._last_error=type(e).__name__
            else:
                logger.error("Chat error: %s", e, exc_info=True)
                self._last_error = f"{type(e).__name__}: {e}"
            from .model_modes import ModeUnavailable
            from .stage_deadline import StageDeadline
            trace=active_trace.get() or {}
            marks=trace.get("marks",{})
            if ("send_attempt" not in marks and
                isinstance(e,(ModeUnavailable,StageDeadline,RuntimeError)) and
                not isinstance(e,(AuthExpiredError,RateLimitError)) and
                ("navigation_start" in marks or "validation_start" in marks)):
                probe=getattr(self._driver,"_raise_page_blocker",None)
                if probe:
                    try:
                        await probe()
                    except AuthExpiredError as blocker:
                        e=blocker
                    except Exception:
                        pass
            response = self._error_response(e)
            response.headers["x-should-retry"] = "false"
            return response

    def _remember_failed(self,fingerprint,exc=None):
        from .json_bridge import BridgeError
        from .cdp_driver import SendReadinessError
        trace=active_trace.get() or {}
        if trace.get("bridge_sse_done_written") or trace.get("ui_rate_limit_no_send"):
            return
        code=trace.get("bridge_stream_error",{}).get("error_code")
        if not code:
            from .api_errors import classify
            code="cancelled" if isinstance(exc,asyncio.CancelledError) else classify(exc)[1] if exc else "browser_error"
        from .completed_turn_recovery import duplicate_cooldown
        cooldown=duplicate_cooldown(code=code,submitted="submitted" in trace.get("marks",{}),
            completed=bool(trace.get("bridge_completed_turn_recovery") and trace.get("bridge_failed_conversation_id")),cid=trace.get("bridge_failed_conversation_id"))
        self._failed_requests[fingerprint]={"expires":time.monotonic()+cooldown,"code":code,"request_id":trace.get("id")}

    async def _check_circuit_or_recover(self) -> None:
        """Fail-fast if a breaker is open, with one exception: if AUTH_EXPIRED
        is the open breaker, probe auth recovery first (the user may have logged
        back in via the browser since the trip). If recovery succeeds the breaker
        is reset and the request proceeds; if it fails, or if a non-auth breaker
        is open, raise CircuitOpenError.

        Called at each fail-fast checkpoint (pre-lock, post-lock, streaming
        pre-prepare). Does NOT drive a chat send — recovery is a lightweight
        ``/api/auth/session`` token fetch via ``driver.recover_auth()``.
        """
        if self._rate_guard is not None:
            self._rate_guard.check()
        open_kind = self._breakers.first_open()
        if open_kind is None:
            return
        if open_kind is BreakerKind.AUTH_EXPIRED and self._rate_guard is None:
            if await self._driver.recover_auth():
                # Auth restored — re-check in case another breaker is also open.
                open_kind = self._breakers.first_open()
                if open_kind is None:
                    return
        raise CircuitOpenError(open_kind)

    # ── Error mapping ─────────────────────────────────────────

    def _error_response(self, exc: Exception) -> web.Response:
        from .api_errors import error_response
        if isinstance(exc, RateLimitError) and self._rate_guard is not None and not getattr(exc, "local_cooldown", False):
            self._rate_guard.note_rate_limit(exc.retry_after)
        if isinstance(exc, AuthExpiredError) and self._rate_guard is not None:
            self._rate_guard.block_auth(getattr(exc, "code", "auth_required"))
        return error_response(exc)

    # ── Response formatters ───────────────────────────────────

    async def _bridge_collect(self, text, model, timeout, response=None, *, repair=False, live_callback=None, literal=False, kind=None, progress_callback=None):
        from .completion_detector import DetectorBudgets
        from .json_bridge import BridgeError,MAX_REPLY
        backend_model="gpt-6.2-thinking" if model.endswith(("-medium","-high")) else "gpt-6.2"
        budgets=DetectorBudgets.from_config(self._config.chatgpt,backend_model)
        # Only the API protocol encoder opts in to literal transport.
        # Warmup and other internal plain prompts retain the original sender.
        source=self._driver.send_and_stream(text,timeout=timeout,budgets=budgets,model=backend_model,buffered=True,live=live_callback is not None,literal=literal)
        trace=active_trace.get()
        attempt={"kind":kind or ("repair" if repair else "initial"),"outcome":"incomplete","submission_state":"not_submitted"}
        started=time.monotonic()
        if trace is not None:
            trace.pop("bridge_empty_terminal_recovered",None)
            trace.setdefault("bridge_attempts",[]).append(attempt)
            trace["_bridge_active_attempt"]=attempt
        audit_event("model_attempt_started",kind=attempt["kind"],input_chars=len(text))
        chunks=[];size=0;terminal=False;oversized=False;completed=False;final_text=None
        received_raw=False
        async def progress_tick():
            if progress_callback is None:return
            phase=("receiving" if received_raw else "waiting"
                   if attempt["submission_state"] in ("submitted","acknowledged") else "sending")
            await progress_callback(phase,heartbeat=True)
        iterator=(self._stream_keepalive(response,source,interval=3 if progress_callback else 15,
                    on_tick=progress_tick if progress_callback else None) if response is not None else source)
        try:
            if progress_callback is not None:await progress_callback("sending")
            async for chunk in iterator:
                replacement = getattr(chunk,"replace_snapshot",False)
                if (chunk.delta or replacement) and not received_raw:
                    received_raw=True
                    if progress_callback is not None:await progress_callback("receiving")
                if replacement:
                    # Raw provisional history is superseded, not appended.
                    # Never treat this as a second upstream submission.
                    chunks=[];size=0;oversized=False
                    attempt["raw_revisions"]=attempt.get("raw_revisions",0)+1
                if chunk.delta or replacement:
                    if chunk.delta:
                        mark("first_content")
                        mark("last_content",replace=True)
                    size+=len(chunk.delta)
                    if size>MAX_REPLY:oversized=True
                    if not oversized:
                        chunks.append(chunk.delta)
                        if live_callback is not None:await live_callback(chunk.delta,replacement=replacement)
                if chunk.finish_reason:
                    if chunk.finish_reason!="stop":raise RuntimeError("Unexpected terminal reason")
                    terminal=True
                    final_text=getattr(chunk,"final_text",None)
            completed=True
            attempt["delta_chars"] = size
            if isinstance(final_text,str):
                attempt["snapshot_matches_deltas"] = None if oversized else final_text == "".join(chunks)
                size=len(final_text);oversized=size>MAX_REPLY
                attempt["text_source"]="final_snapshot"
                if not oversized:chunks=[final_text]
            else:attempt["text_source"]="delta_fallback"
        finally:
            try:
                await iterator.aclose()
            finally:
                attempt.update(elapsed_ms=round((time.monotonic()-started)*1000,3),
                               output_chars=size,outcome="oversized" if completed and terminal and oversized else "complete" if completed and terminal else "incomplete")
                if trace is not None:trace.pop("_bridge_active_attempt",None)
                audit_event("model_attempt_finished",**attempt)
        if not terminal:raise RuntimeError("Response ended without verified completion")
        return "" if oversized else "".join(chunks)

    async def _bridge_repair(self,identity,model,timeout,response,*,live_callback=None,body=None,payload=None,kind="repair",progress_callback=None,plain_warning=None):
        """One guarded follow-up send; the caller owns the bounded retry budget."""
        from .json_bridge import BridgeError,REPAIR,encode_prompt,check_prompt_budget,repair_prompt
        from .model_modes import ID_RE
        from .rest_owned_pool import OwnedDriverBrowser,wait_completed_ui
        from .kestrel import bounded_int
        from urllib.parse import urlparse,parse_qs
        d=self._driver
        target,socket,initial_document=identity
        trace=active_trace.get()
        def reject(reason,message,*,identity_unverified=False):
            if trace is not None:
                trace["bridge_repair_guard_reason"]=reason
                if identity_unverified:
                    trace["bridge_repair_identity_unverified"]=True
            audit_event("repair_guard_rejected",kind=kind,reason=reason)
            raise BridgeError(message)
        if (not self._foreground_gate or not target or not d.has_owned_target or
                d.target_id!=target or d._ws is not socket or not d.is_connected):
            reject("owned_identity_unavailable","Repair refused: owned identity unavailable",identity_unverified=True)
        # No navigation, no replay, no repair when the account guard blocks.
        await self._check_circuit_or_recover()
        cid=d._current_conv_id
        async def route():
            value=await d._js_strict("location.href",timeout=3)
            if not isinstance(value,str):
                reject("route_unavailable","Repair route unavailable",identity_unverified=True)
            if self._using_temporary:
                u=urlparse(value)
                if u.scheme!="https" or u.netloc!="chatgpt.com" or u.path!="/" or parse_qs(u.query).get("temporary-chat")!=["true"]:
                    reject("temporary_route_unverified","Temporary repair route not verified",identity_unverified=True)
            elif not isinstance(cid,str) or not ID_RE.fullmatch(cid) or not d._is_url_at_conversation(value,cid):
                reject("conversation_route_unverified","Repair conversation not verified",identity_unverified=True)
            return value
        before=await route()
        doc=await d._js_strict("performance.timeOrigin",timeout=3)
        if type(doc) not in (int,float):
            reject("document_unavailable","Repair document unavailable",identity_unverified=True)
        if self._using_temporary and doc!=initial_document:
            reject("temporary_document_changed","Temporary repair document changed",identity_unverified=True)
        # Wait before acquiring the send lease: the lease itself requires an
        # editable composer, and SSE DONE may precede the UI's idle state.
        settle_seconds=bounded_int("KESTREL_COMPLETED_UI_SETTLE_SECONDS",10,1,30)
        async def settle(purpose,timeout):
            outcome=await wait_completed_ui(d,target=target,socket=socket,cid=cid,
                route=before,document=doc,predicate=OwnedDriverBrowser.recycle_safe_expression(),
                guard=self._foreground_gate.guard,purpose=purpose,timeout=timeout)
            if outcome!="ready":
                reject(outcome,"Repair composer or identity is not safely ready",
                       identity_unverified=outcome=="identity_changed")
        await settle("repair_prelease",settle_seconds)
        async with self._foreground_gate.scope(d) as lease:
            await lease.verify()
            if d.target_id!=target or d._ws is not socket or await route()!=before or await d._js_strict("performance.timeOrigin",timeout=3)!=doc:
                reject("identity_changed","Repair identity changed",identity_unverified=True)
            # Recheck after lease acquisition; no draft mutation or relaxed
            # identity rule is permitted just because the previous reply ended.
            await settle("repair_under_lease",min(3,settle_seconds))
            await lease.verify()
            if trace is not None:
                if kind=="repair":trace["bridge_repair_attempted"]=True
                else:trace["bridge_catalog_followup_attempted"]=True
            audit_event("bridge_followup_started",kind=kind)
            logger.info("JSON bridge internal follow-up started kind=%s",kind)
            from .literal_composer import enabled as literal_enabled
            literal=literal_enabled() if plain_warning is None else False
            repair_text=(plain_warning if plain_warning is not None else
                encode_prompt(payload if payload is not None else repair_prompt(body) if body is not None else REPAIR,literal=literal))
            check_prompt_budget(repair_text,literal=literal)
            if trace is not None and plain_warning is not None:trace["bridge_plain_warning"]=True
            try:
                return await self._bridge_collect(repair_text,model,timeout,response,repair=kind=="repair",
                                                 kind=kind,live_callback=live_callback,literal=literal,
                                                 progress_callback=progress_callback)
            finally:
                if trace is not None:trace.pop("bridge_plain_warning",None)

    async def _bridge_response(self,request,model,text,timeout,body):
        from .json_bridge import (BridgeError, ignored, reply_shape, reply_diagnostics,
                                  uses_plain_text, parse_error_diagnostics, capture_once, CAPTURE, strict_loads, prompt_encoding,
                                  post_tool_turn, post_tool_guard_enabled, tool_action_enabled,batch_tool_calling_enabled,
                                  mcp_codemode_discovery_enabled)
        from .model_modes import public_conversation_id
        from . import responses_adapter
        responses_api = responses_adapter.REQUEST_BODY in request
        d=self._driver
        initial_document=await d._js_strict("performance.timeOrigin",timeout=3) if self._using_temporary else None
        identity=(d.target_id,d._ws,initial_document)
        response=None
        cid="chatcmpl-"+uuid.uuid4().hex[:29]
        created=int(time.time())
        hints=ignored(body)
        headers={"X-Kestrel-JSON-Bridge":"1"}
        if hints:headers["X-Kestrel-Ignored-Parameters"]=",".join(hints)
        trace=active_trace.get()
        omitted=trace.get("bridge_ignored_message_fields",[]) if trace else []
        if omitted:headers["X-Kestrel-Ignored-Message-Fields"]=",".join(omitted)
        include_usage=(body.get("stream_options") or {}).get("include_usage") is True
        progress_enabled=(body.get("stream",False) and not responses_api
                          and os.getenv("KESTREL_STREAM_PROGRESS","1")=="1")
        # Keep the optional metadata-only diagnostic mode, but restore
        # visible server status for reasoning-compatible clients. This is
        # synthetic progress, never model reasoning.
        progress_mode=os.getenv("KESTREL_STREAM_PROGRESS_MODE","reasoning")
        if progress_mode not in ("metadata","reasoning"):progress_mode="metadata"
        if progress_enabled:
            headers["X-Kestrel-Stream-Progress"]="1"
            headers["X-Kestrel-Stream-Progress-Mode"]=progress_mode
            audit_event("stream_progress_mode",mode=progress_mode)
        if body.get("stream",False):
            await self._check_circuit_or_recover()
            if trace is not None:headers["X-Request-ID"]=trace["id"]
            response=web.StreamResponse(headers={**headers,"Cache-Control":"no-cache, no-transform","X-Accel-Buffering":"no"})
            response.content_type="text/event-stream"
            await response.prepare(request)
            if trace is not None:trace["bridge_stream_http_status"]=response.status
        def chunk(delta,finish=None,**extra):
            return {"id":cid,"object":"chat.completion.chunk","created":created,"model":model,
                    "choices":[{"index":0,"delta":delta,"logprobs":None,"finish_reason":finish}],
                    **({"usage":None} if include_usage else {}),**extra}
        from .live_content import ContentStream
        from .stream_guard import parse_reply as guarded_parse_reply
        plain_text = uses_plain_text(body)
        choice = body.get("tool_choice")
        fmt = body.get("response_format") or {"type":"text"}
        # Structured output and forced/named tool calls must be verified
        # before any output; Responses API retains its existing event model.
        live_enabled = (response is not None and not responses_api and
                        os.getenv("KESTREL_LIVE_CONTENT", "1") == "1" and
                        (plain_text or os.getenv("KESTREL_LIVE_UNVALIDATED_JSON", "1") == "1") and
                        fmt["type"] == "text" and choice in (None,"auto","none"))
        projector = ContentStream(plain=plain_text) if live_enabled else None
        live_attempt = "initial"
        async def write_live_frame(frame):
            wire=("data: "+json.dumps(frame,ensure_ascii=True)+"\n\n").encode()
            async with stage_deadline("stream_write",10):
                await response.write(wire)
            # Preserve the existing optional response-body log, without
            # logging individual text fragments or retaining an unbounded copy.
            if os.getenv("KESTREL_LOG_RESPONSE_BODY","1") == "1":
                recorded=response.setdefault("bridge_live_log",bytearray())
                if len(recorded)+len(wire)<=8*1024*1024 and not response.get("bridge_live_log_truncated"):
                    recorded.extend(wire)
                else:
                    response["bridge_live_log_truncated"]=True
        from .stream_progress import StreamProgress
        progress=StreamProgress() if progress_enabled else None
        role_sent=False
        async def send_role():
            nonlocal role_sent
            if not role_sent:
                await write_live_frame(chunk({"role":"assistant","content":""}))
                role_sent=True
        def progress_frame(phase,*,heartbeat=False):
            if progress is None:return None
            entry=progress.frame(phase,heartbeat=heartbeat)
            if entry is None:return None
            delta={"reasoning_content":entry["text"]} if progress_mode=="reasoning" else {}
            return chunk(delta,kestrel_progress=entry["metadata"])
        async def send_progress(phase,*,heartbeat=False):
            # Do not keep inserting waiting notices after actual assistant
            # text has started. A terminal error is buffered separately.
            if projector is not None and projector.emitted:return
            frame=progress_frame(phase,heartbeat=heartbeat)
            if frame is None:return
            await send_role()
            await write_live_frame(frame)
            audit_event("stream_progress",**frame["kestrel_progress"])
        progress_callback=send_progress if progress_enabled else None
        async def live_content(delta, *, replacement=False):
            if replacement:
                content = projector.rebase(delta)
                audit_event("delta_guard_revision",attempt=live_attempt,raw_chars=len(delta),emitted_chars=len(projector.emitted),
                            new_chars=len(content),revision=projector.revisions,
                            projection_frozen=projector.disabled,reason=projector.fallback_reason)
            else:
                content = projector.feed(delta)
            if not content:
                return
            if projector.frames == 0:
                await send_role()
            frame_started=time.time_ns()
            await write_live_frame(chunk({"content":content}))
            frame_written=time.time_ns()
            projector.emitted += content
            projector.frames += 1
            if os.getenv("KESTREL_CLIENT_TRACE","1")=="1":
                audit_event("client_trace_frame",attempt=live_attempt,frame=projector.frames,chars=len(content),
                            write_started_ns=frame_started,write_completed_ns=frame_written,
                            write_ms=round((frame_written-frame_started)/1e6,3))
            if projector.frames == 1:
                mark("client_first_content")
                audit_event("live_content_first",attempt=live_attempt,chars=len(content),wrapper=projector.wrapper)
            trace = active_trace.get()
            if trace is not None:
                trace["bridge_live_content_chars"] = len(projector.emitted)
                trace["bridge_live_content_frames"] = projector.frames
        raw = initial_reply = None
        trace = active_trace.get()
        if trace is not None:
            trace["bridge_empty_terminal_allowed"]=not plain_text
        shape = (trace or {}).get("request_shape", {})
        catalog_reference = request.get("kestrel_tool_catalog_reference") or {}
        from .bridge_middleware import BridgeTurnManager
        middleware=BridgeTurnManager(body,catalog_reference)
        if request.get("kestrel_completed_turn_recovery"):
            # This incoming request is already the one correction attempt.
            # Do not automatically send yet another correction/catalog turn.
            middleware.claim("repair")
            if trace is not None:trace["bridge_completed_turn_recovery"]=True
            audit_event("completed_turn_recovery_started",mode="format_only")
        post_tool = post_tool_guard_enabled() and post_tool_turn(body["messages"]) and not plain_text
        audit_event("browser_input", model=model, stream=bool(response is not None),
                    message_count=shape.get("message_count"), role_counts=shape.get("role_counts"),
                    tool_count=shape.get("tool_count", 0), input_chars=len(text),
                    continuation=bool(request.get("kestrel_history_match")),
                    tool_catalog_reused=bool(catalog_reference),
                    tool_catalog_reuses=catalog_reference.get("reuse_count",0),
                    catalog_refresh_deferred=bool(catalog_reference.get("refresh_deferred_for_tool_result")),
                    post_tool_guard=post_tool,tool_action_guard=tool_action_enabled(body),
                    batch_tool_calling=batch_tool_calling_enabled(body),parallel_tool_calls=body.get("parallel_tool_calls",True),
                    mcp_codemode_discovery=mcp_codemode_discovery_enabled(body),
                    tool_choice_mode="named" if isinstance(choice,dict) else choice or ("auto" if body.get("tools") else "none"),
                    live_content_enabled=live_enabled, prompt_encoding_policy=prompt_encoding())
        try:
            from .literal_composer import enabled as literal_enabled
            raw=await self._bridge_collect(text,model,timeout,response,live_callback=live_content if live_enabled else None,
                                           literal=literal_enabled(),progress_callback=progress_callback)
            initial_reply = raw
            trace=active_trace.get()
            if trace is not None and trace.get("bridge_empty_terminal_recovered"):
                # Recovery itself is read-only. If the recovered candidate
                # fails validation, fail closed instead of sending a repair
                # or a catalog follow-up for an older public node.
                if middleware.followup_kind is None:middleware.claim("repair")
                audit_event("empty_terminal_followup_disabled")
            shape=reply_shape(raw)
            if trace is not None:trace["bridge_initial_reply_shape"]=shape
            audit_event("reply_shape",attempt="initial",**reply_diagnostics(raw))
            # Control replies are consumed locally, never exposed as client
            # tool calls or content. The same verified-chat guard is reused.
            if not plain_text and middleware.wants_catalog(raw) and not (projector and projector.emitted):
                if projector is not None:
                    projector=ContentStream(plain=False)
                live_attempt="tool_catalog"
                audit_event("bridge_catalog_requested",tool_count=len(body.get("tools") or []))
                await send_progress("catalog")
                raw=await self._bridge_repair(identity,model,timeout,response,
                    payload=middleware.catalog(),kind="tool_catalog",
                    live_callback=live_content if live_enabled else None,progress_callback=progress_callback)
                if trace is not None:trace["bridge_catalog_supplied"]=True
                audit_event("reply_shape",attempt="tool_catalog",**reply_diagnostics(raw))
            await send_progress("validating")
            try:
                if plain_text:
                    if not raw.strip():
                        raise RuntimeError("Browser returned no usable text")
                    message, finish = {"role": "assistant", "content": raw}, "stop"
                else:
                    message,finish=guarded_parse_reply(raw,body,emitted=projector.emitted if projector else "")
            except BridgeError as exc:
                trace=active_trace.get()
                if trace is not None:
                    trace["bridge_invalid_first_response"]=True
                    trace["bridge_initial_failure_reason"]=exc.reason
                audit_event("json_validation",attempt="initial",outcome="invalid",reason=exc.reason,
                            **parse_error_diagnostics(exc))
                # Only a structural decoding failure can receive a bounded
                # prefix-preserving correction after public text was sent.
                # The correction is fully buffered and its prefix checked
                # before any new text or tool proposal is released.
                emitted_prefix=projector.emitted if projector is not None else ""
                prefix_repair=bool(emitted_prefix and
                    middleware.can_repair_preserving_emitted_prefix(exc.reason,emitted_prefix))
                if emitted_prefix and not prefix_repair:
                    if trace is not None:trace["bridge_failure_reason"]=exc.reason
                    audit_event("live_content_aborted",reason=exc.reason,chars=len(projector.emitted))
                    if trace is not None and (CAPTURE / "capture-next-failure").is_file():
                        try:
                            capture_once({
                                "route": request.path,
                                "request": await request.json(loads=strict_loads),
                                "browser_input": text,
                                "browser_attempts": trace.get("bridge_attempts", []),
                                "initial_reply": initial_reply,
                                "repair_reply": None,
                                "initial_failure_reason": exc.reason,
                                "failure_reason": exc.reason,
                            }, trace["id"], failure=True)
                        except (ValueError, TypeError, RecursionError, OSError):
                            audit_event("private_capture", outcome="unavailable")
                    raise
                if middleware.followup_kind is not None:
                    if trace is not None:trace["bridge_failure_reason"]=exc.reason
                    audit_event("bridge_followup_exhausted",kind=middleware.followup_kind,reason=exc.reason)
                    raise
                from .json_bridge import warning_retry_limit,format_warning
                # Only format failures without irreversible output qualify for
                # the plain warning sequence. Semantic and prefix repairs keep
                # the original single guarded follow-up.
                warning_limit=warning_retry_limit() if exc.reason=="invalid_json" and not emitted_prefix else 0
                try:
                    raw = None
                    live_repair = (projector is not None and not projector.emitted
                                   and os.getenv("KESTREL_LIVE_REPAIR","1")=="1")
                    if live_repair:
                        # Initial attempt emitted no client text. Discard its
                        # provisional parser state, not the verified history.
                        projector = ContentStream(plain=False)
                        live_attempt = "repair"
                    audit_event("live_repair_start",enabled=live_repair,prefix_preserving=prefix_repair)
                    if prefix_repair:
                        live_attempt="prefix_preserving_repair"
                        if trace is not None:trace["bridge_prefix_repair_attempted"]=True
                        audit_event("prefix_preserving_repair_started",reason=exc.reason,
                                    emitted_chars=len(emitted_prefix))
                        repair_payload=middleware.repair_reply_preserving_emitted_prefix(exc.reason,emitted_prefix)
                    else:
                        repair_payload=middleware.repair(exc.reason)
                    # Warnings are local to this incoming API request. No
                    # catalog follow-up, tool execution, or second send after
                    # a transport/identity error is permitted.
                    warning_cid=d._current_conv_id
                    for warning_no in range(1,(warning_limit or 1)+1):
                        if warning_limit:
                            if d._current_conv_id!=warning_cid:
                                from .network_reply import NetworkReplyError
                                raise NetworkReplyError("conversation_identity_unverified",conversation_id=warning_cid)
                            audit_event("json_format_warning",warning=warning_no,maximum=warning_limit,phase="pre_send")
                            # Each warning answer is independently projected.
                            # Only restart if no client text has been emitted.
                            if warning_no>1 and projector is not None:
                                projector=ContentStream(plain=False)
                        await send_progress("repairing")
                        raw=await self._bridge_repair(identity,model,timeout,response,body=body,
                                                      payload=repair_payload,
                                                      plain_warning=format_warning(warning_no) if warning_limit else None,
                                                      live_callback=live_content if live_repair else None,
                                                      progress_callback=progress_callback)
                        if warning_limit:
                            if trace is not None:trace["bridge_json_warning_count"]=warning_no
                            audit_event("json_format_warning_completed",warning=warning_no,maximum=warning_limit)
                        if warning_limit and d._current_conv_id!=warning_cid:
                            from .network_reply import NetworkReplyError
                            raise NetworkReplyError("conversation_identity_unverified",conversation_id=warning_cid)
                        await send_progress("validating")
                        shape=reply_shape(raw)
                        if trace is not None:trace["bridge_repair_reply_shape"]=shape
                        audit_event("reply_shape",attempt="repair",**reply_diagnostics(raw))
                        try:
                            message,finish=guarded_parse_reply(raw,body,attempt="repair",emitted=projector.emitted if projector else "")
                        except BridgeError as warning_error:
                            if (warning_limit and warning_no<warning_limit and warning_error.reason=="invalid_json"
                                    and not (projector and projector.emitted)
                                    and not (trace and trace.get("bridge_empty_terminal_recovered"))):
                                audit_event("json_format_warning_rejected",warning=warning_no,reason=warning_error.reason)
                                continue
                            raise
                        break
                    if prefix_repair:
                        # Strict parse success alone does not establish
                        # compatibility with the irrevocable client prefix.
                        projector.remaining(message["content"])
                        if trace is not None:trace["bridge_prefix_repair_succeeded"]=True
                        audit_event("prefix_preserving_repair_finished",outcome="accepted",
                                    emitted_chars=len(emitted_prefix),
                                    remaining_chars=len(message["content"])-len(emitted_prefix),
                                    tool_calls=len(message.get("tool_calls",[])))
                except BridgeError as repair_error:
                    if prefix_repair:
                        audit_event("prefix_preserving_repair_finished",outcome="rejected",
                                    reason=repair_error.reason,emitted_chars=len(emitted_prefix))
                    if trace is not None:trace["bridge_failure_reason"]=repair_error.reason
                    audit_event("json_validation",attempt="repair",outcome="failed",reason=repair_error.reason,
                                **parse_error_diagnostics(repair_error))
                    if projector is not None and projector.emitted:
                        audit_event("live_content_aborted",attempt="repair",reason=repair_error.reason,
                                    chars=len(projector.emitted))
                    if trace is not None and (CAPTURE / "capture-next-failure").is_file():
                        try:
                            capture_once({
                                "route": request.path,
                                "request": await request.json(loads=strict_loads),
                                "browser_input": text,
                                "browser_attempts": trace.get("bridge_attempts", []),
                                "initial_reply": initial_reply,
                                "repair_reply": raw,
                                "initial_failure_reason": exc.reason,
                                "failure_reason": repair_error.reason,
                            }, trace["id"], failure=True)
                        except (ValueError, TypeError, RecursionError, OSError):
                            audit_event("private_capture", outcome="unavailable")
                    raise
                if trace is not None:trace["bridge_repair_succeeded"]=True
            try:
                remaining_content = projector.remaining(message["content"]) if projector is not None else message["content"]
            except BridgeError:
                if trace is not None:trace["bridge_failure_reason"]="live_content_changed"
                audit_event("delta_guard_rejected",reason="live_content_changed",chars=len(projector.emitted),
                            revisions=projector.revisions)
                raise
            if projector is not None:
                audit_event("live_content_complete",attempt=live_attempt,frames=projector.frames,chars=len(projector.emitted),
                            buffered_chars=len(remaining_content or ""),wrapper=projector.wrapper,
                            raw_revisions=projector.revisions,fallback_reason=projector.fallback_reason or
                                ("no_content_prefix" if not projector.started else None) or
                                ("no_early_content" if not projector.frames else None))
            # A single validated assistant batch may contain repeated
            # identical proposals. Filter once, before assigning SSE indices
            # or remembering the client-visible history. Keep prior turns
            # and distinct calls intact; never bypass original validation.
            if finish=="tool_calls":
                from .duplicate_tool_guard import filter_calls
                message,removed=filter_calls(message)
                if removed:
                    audit_event("duplicate_tool_guard",removed=removed,
                                original_count=len(message["tool_calls"])+removed,
                                forwarded_count=len(message["tool_calls"]))
                    if (guard_trace:=active_trace.get()) is not None:
                        guard_trace["bridge_duplicate_tool_calls_removed"]=removed
                    await send_progress("duplicate_tools")
            trace=active_trace.get()
            if trace is not None:
                trace.update(bridge_finish_reason=finish,bridge_tool_call_count=len(message.get("tool_calls",[])),
                             bridge_response_chars=len(raw))
            audit_event("text_reply" if plain_text else "json_validation",outcome="valid",finish_reason=finish,tool_call_count=len(message.get("tool_calls",[])))
            if tool_action_enabled(body):
                audit_event("tool_action_outcome",finish_reason=finish,
                            tool_call_count=len(message.get("tool_calls",[])),
                            post_tool_result=post_tool_turn(body["messages"]))
            await send_progress("validated")
            conv_id=public_conversation_id(model,d._current_conv_id)
            extra={}
            if not self._using_temporary:
                from .network_reply import NetworkReplyError
                from urllib.parse import urlparse
                expected=(request.get("kestrel_history_match") or (body.get("conversation_id"),))[0]
                if not conv_id or (expected and conv_id.lower()!=expected.lower()):
                    if trace is not None and conv_id:trace["bridge_uncertain_conversation_id"]=conv_id
                    raise NetworkReplyError("conversation_identity_unverified",conversation_id=conv_id)
                # The API identity is the real browser route, not the
                # completion ID, a tab identifier, or a guessed UUID.
                # A freshly saved chat may update the URL just after DONE.
                route=None
                for index in range(5):
                    if d.target_id!=identity[0] or d._ws is not identity[1]:break
                    route=await d._js_strict("location.href",timeout=3)
                    if isinstance(route,str) and d._is_url_at_conversation(route,conv_id):break
                    route=None
                    if index<4:await asyncio.sleep(.2)
                if (not route or d.target_id!=identity[0] or d._ws is not identity[1]):
                    if trace is not None:trace["bridge_uncertain_conversation_id"]=conv_id
                    raise NetworkReplyError("conversation_route_unverified",conversation_id=conv_id)
                u=urlparse(route)
                extra={"conversation_id":conv_id,"conversation_url":u.scheme+"://"+u.netloc+u.path.rstrip("/")}
                audit_event("conversation_identity_verified",conversation_id=conv_id)
            if responses_api:
                result = responses_adapter.result(cid, created, model, message, body)
                result.update(extra)
                if response is None:
                    response = web.json_response(result, headers=headers)
                else:
                    response["bridge_pending_sse"] = responses_adapter.stream_response(result)
                    response["bridge_responses_sse"] = True
                    if trace is not None:
                        trace["bridge_delivery_state"] = "buffered"
            elif response is not None:
                # The remaining text is fully validated now. Deliver it
                # immediately; only tool calls and terminal completion wait
                # for the owned lease to return. No fake token pacing.
                tail_written=False
                if projector is not None and remaining_content:
                    await send_role()
                    await write_live_frame(chunk({"content":remaining_content}))
                    audit_event("validated_content_tail",chars=len(remaining_content))
                    tail_written=True
                frames=[] if role_sent else [chunk({"role":"assistant","content":""})]
                if not tail_written and remaining_content is not None and (remaining_content or not (projector and projector.frames)):
                    frames.append(chunk({"content":remaining_content}))
                if message.get("refusal") is not None:
                    frames.append(chunk({"refusal":message["refusal"]}))
                if message.get("tool_calls"):
                    calls=[{"index":i,**call} for i,call in enumerate(message["tool_calls"])]
                    frames.append(chunk({"tool_calls":calls}))
                frames.append(chunk({},finish,**extra))
                # Do not expose DONE while this worker still holds the owned
                # lease. Client closure can otherwise cancel the dispatcher
                # after a perfectly valid answer was generated.
                response["bridge_pending_sse"]=b"".join(
                    ("data: "+json.dumps(frame,ensure_ascii=True)+"\n\n").encode() for frame in frames
                )+b"data: [DONE]\n\n"
                if trace is not None:trace["bridge_delivery_state"]="buffered"
            else:
                message={"refusal":None,"annotations":[],**message}
                response=web.json_response({"id":cid,"object":"chat.completion","created":created,"model":model,
                    **extra,"choices":[{"index":0,"message":message,"logprobs":None,"finish_reason":finish}]},headers=headers)
            if conv_id is not None:
                response["kestrel_history_reply"] = message
            self._last_conv_id=conv_id
            self._last_successful_send_at=time.time()
            self._successful_responses+=1
            return response
        except asyncio.CancelledError:
            if response is not None:response["send_failed"]=True
            raise
        except Exception as exc:
            # A fully completed original/repair turn with invalid protocol
            # output is not an uncertain transport. Preserve the verified
            # conversation ID for the caller's recovery, including nonstream.
            trace=active_trace.get()
            attempts=(trace or {}).get("bridge_attempts",[])
            if (isinstance(exc,BridgeError) and attempts
                and not (trace or {}).get("bridge_repair_identity_unverified")
                and all(a.get("outcome")=="complete" for a in attempts)):
                failed_cid=public_conversation_id(model,d._current_conv_id)
                if failed_cid is not None:
                    trace["bridge_failed_conversation_id"]=failed_cid
            if response is None:raise
            response["send_failed"]=True
            if isinstance(exc,RateLimitError):
                if self._rate_guard is not None and not getattr(exc,"local_cooldown",False):self._rate_guard.note_rate_limit(exc.retry_after)
                response["rate_limit_retry_after"]=exc.retry_after
            if isinstance(exc,AuthExpiredError) and self._rate_guard is not None:self._rate_guard.block_auth(getattr(exc, "code", "auth_required"))
            logger.warning("JSON bridge stream failed: %s",type(exc).__name__)
            error=self._error_response(exc)
            payload=json.loads(error.text)
            trace=active_trace.get()
            if trace is not None:
                from .api_audit import error_fields
                trace["bridge_stream_error"]=error_fields(error)
            pending_error=(
                responses_adapter.stream_error(payload["error"]) if responses_api else
                ("data: " + json.dumps(payload, ensure_ascii=True) + "\n\n").encode())
            # No extra socket write from the exception handler. Deliver the
            # status with the terminal error through normal lease finalization.
            failure_frame=progress_frame("failed")
            if failure_frame is not None:
                prefix=[] if role_sent else [chunk({"role":"assistant","content":""})]
                prefix.append(failure_frame)
                pending_error=b"".join(("data: "+json.dumps(f,ensure_ascii=True)+"\n\n").encode() for f in prefix)+pending_error
                audit_event("stream_progress_buffered",**failure_frame["kestrel_progress"])
            response["bridge_pending_sse"]=pending_error
            if trace is not None:trace["bridge_delivery_state"]="buffered_error"
            return response

    async def _full_response(
        self, request: web.Request, model: str, text: str, timeout: float
    ) -> web.Response:
        """Non-streaming: collect all chunks, return one JSON.

        A rate-limit error ends this attempt.
        """
        # P1: resolve model-aware detector budgets from config.
        from .completion_detector import DetectorBudgets

        backend_model = "gpt-6.2-thinking" if model.endswith(("-medium","-high")) else "gpt-6.2"
        budgets = DetectorBudgets.from_config(self._config.chatgpt, backend_model)

        async def _send_and_collect() -> str:
            collected = []
            terminal=False
            async for chunk in self._driver.send_and_stream(
                text, timeout=timeout, budgets=budgets, model=backend_model,
            ):
                if chunk.delta:
                    mark("first_content")
                    mark("last_content", replace=True)
                    collected.append(chunk.delta)
                if chunk.finish_reason:
                    if chunk.finish_reason!="stop":
                        raise RuntimeError("Unexpected terminal reason")
                    terminal=True
            if not terminal:
                raise RuntimeError("Response ended without verified completion")
            return "".join(collected)

        full_text = await _send_and_collect()

        from .model_modes import public_conversation_id
        conv_id = public_conversation_id(model, self._driver._current_conv_id)
        self._last_conv_id = conv_id
        self._last_successful_send_at = time.time()
        self._successful_responses += 1

        return web.json_response(
            {
                "id": f"chatcmpl-{uuid.uuid4().hex[:29]}",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": model,
                **({"conversation_id": conv_id} if conv_id is not None else {}),
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": full_text},
                        "finish_reason": "stop",
                    }
                ],
                # The UI does not expose authoritative token usage. Omit rather than fabricate.
            }
        )

    async def _stream_response(
        self, request: web.Request, model: str, text: str, timeout: float
    ) -> web.Response:
        """Streaming: SSE chunks as they arrive.

        Rate-limit handling for streaming is split, because once
        ``resp.prepare()`` commits the HTTP 200 status we can no longer send a
        429:

        - **Pre-flight** (before prepare): a single DOM scan. If throttled, we return a
          proper 429 here while the status is still changeable.
        - **Mid-stream** (after prepare): a throttle is rare here (pre-flight
          cleared it), but if one occurs it falls back to the inline
          ``[Error: ...]`` SSE chunk — documented as a known limitation.
        """
        # P1: resolve model-aware detector budgets from config.
        from .completion_detector import DetectorBudgets

        backend_model = "gpt-6.2-thinking" if model.endswith(("-medium","-high")) else "gpt-6.2"
        budgets = DetectorBudgets.from_config(self._config.chatgpt, backend_model)

        async def _preflight() -> None:
            """Raise RateLimitError if the pop-up is present right now."""
            try:
                scan = await self._driver._js_strict(
                    "(function(){var t=(document.body&&document.body.innerText)||'';"
                    "return JSON.stringify({text:t.slice(0,4000)});})()",
                    timeout=10,
                )
            except Exception:
                # Fail closed before committing an SSE response.
                raise
            try:
                body = json.loads(scan).get("text", "") if scan else ""
            except (json.JSONDecodeError, TypeError):
                body = ""
            if is_rate_limited_text(body):
                raise RateLimitError.from_text(body)

        await _preflight()

        # Circuit-open fail-fast (Phase 4 PR2): final check, after rate-limit
        # preflight but still before prepare() commits HTTP 200. A breaker may
        # have opened during model selection/navigation. After prepare() no
        # status change is possible, so this must stay pre-prepare.
        await self._check_circuit_or_recover()

        resp = web.StreamResponse()
        resp.content_type = "text/event-stream"
        resp.headers["Cache-Control"] = "no-cache"
        resp.headers["Connection"] = "keep-alive"
        await resp.prepare(request)

        cid = f"chatcmpl-{uuid.uuid4().hex[:29]}"
        created = int(time.time())

        # Role chunk
        await self._send_sse(
            resp,
            {
                "id": cid,
                "object": "chat.completion.chunk",
                "created": created,
                "model": model,
                "choices": [
                    {
                        "index": 0,
                        "delta": {"role": "assistant", "content": ""},
                        "finish_reason": None,
                    }
                ],
            },
        )

        try:
            terminal=False
            source=self._driver.send_and_stream(text,timeout=timeout,budgets=budgets,model=backend_model)
            async for chunk in self._stream_keepalive(resp,source):
                if chunk.delta:
                    mark("first_content")
                    mark("last_content", replace=True)
                    await self._send_sse(
                        resp,
                        {
                            "id": cid,
                            "object": "chat.completion.chunk",
                            "created": created,
                            "model": model,
                            "choices": [
                                {
                                    "index": 0,
                                    "delta": {"content": chunk.delta},
                                    "finish_reason": None,
                                }
                            ],
                        },
                    )
                if chunk.finish_reason:
                    if chunk.finish_reason!="stop":
                        raise RuntimeError("Unexpected terminal reason")
                    terminal=True
                    from .model_modes import public_conversation_id
                    conv_id = public_conversation_id(model, self._driver._current_conv_id)
                    self._last_conv_id = conv_id
                    if chunk.finish_reason == "stop":
                        self._last_successful_send_at = time.time()
                        self._successful_responses += 1
                    await self._send_sse(
                        resp,
                        {
                            "id": cid,
                            "object": "chat.completion.chunk",
                            "created": created,
                            "model": model,
                            **({"conversation_id": conv_id} if conv_id is not None else {}),
                            "choices": [
                                {"index": 0, "delta": {}, "finish_reason": chunk.finish_reason}
                            ],
                        },
                    )
            if not terminal:
                raise RuntimeError("Response ended without verified completion")
        except asyncio.CancelledError:
            resp["send_failed"]=True
            raise
        except Exception as e:
            resp["send_failed"]=True
            if isinstance(e,RateLimitError):
                if self._rate_guard is not None and not getattr(e,"local_cooldown",False):
                    self._rate_guard.note_rate_limit(e.retry_after)
                resp["rate_limit_retry_after"]=e.retry_after
            if isinstance(e,AuthExpiredError) and self._rate_guard is not None:
                self._rate_guard.block_auth(getattr(e, "code", "auth_required"))
            # Status was already committed; surface an SSE error object instead
            # of pretending it is assistant content or emitting a success marker.
            logger.warning("Stream failed: %s",type(e).__name__)
            error=self._error_response(e)
            payload=json.loads(error.text)
            trace=active_trace.get()
            if trace is not None:
                from .api_audit import error_fields
                trace["bridge_stream_error"]=error_fields(error)
            await self._send_sse(resp,payload)
        if not resp.get("send_failed",False):
            await resp.write(b"data: [DONE]\n\n")
        await resp.write_eof()
        trace=active_trace.get()
        if trace is not None and not resp.get("send_failed",False):
            trace["client_delivery_wall_ns"]=time.time_ns()
            trace["client_delivery_monotonic"]=time.monotonic()
        return resp

    @staticmethod
    async def _stream_keepalive(resp,source,interval=15,*,on_tick=None):
        queue=asyncio.Queue(maxsize=1)
        async def produce():
            try:
                async for chunk in source:
                    await queue.put((True,chunk))
            except Exception as exc:
                await queue.put((False,exc))
            else:
                await queue.put((False,None))
        producer=asyncio.create_task(produce())
        try:
            while True:
                try:
                    ok,value=await asyncio.wait_for(queue.get(),interval)
                except TimeoutError:
                    if on_tick is not None:await on_tick()
                    async with stage_deadline("stream_write",10):
                        await resp.write(b": keepalive\n\n")
                    continue
                if ok:
                    yield value
                elif value is None:
                    return
                else:
                    raise value
        finally:
            if not producer.done():
                producer.cancel()
            await asyncio.gather(producer,return_exceptions=True)
            await source.aclose()

    @staticmethod
    async def _send_sse(resp: web.StreamResponse, data: dict) -> None:
        async with stage_deadline("stream_write",10):
            await resp.write(f"data: {json.dumps(data)}\n\n".encode())
