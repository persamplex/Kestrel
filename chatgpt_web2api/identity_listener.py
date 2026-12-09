"""A2 identity listener — observes the client-generated message UUID from
ChatGPT's outgoing send POST and exposes it for turn correlation.

Investigation findings (Phase 1, peer-reviewed):
  - The send goes to ``POST /backend-api/f/conversation`` (note the ``/f/``
    prefix — fetch/stream).
  - The POST body's ``messages[0].id`` is a client-generated UUID that
    survives into the backend conversation mapping as the user node's
    ``message.id`` (exact match, verified 12/12).
  - ``Network.requestWillBeSent`` with ``maxPostDataSize=4MB`` carries the
    POST body in ``request.postData`` (100% capture, 12/12).
  - ``window.fetch`` runtime override does NOT work (the frontend captures
    the fetch reference at module load); CDP Network is the ONLY viable
    capture mechanism.

The listener is a target-lifecycle component owned by ``CDPDriver`` (not the
transport — the transport is wire-only). The driver attaches it on
``connect()``/``reconnect()`` and re-arms it on target drift. Per send, the
driver arms a capture scope before ``click_send`` and consumes the captured
UUID after the send fires (the UUID only exists in the POST that
``click_send`` generates).

Handler contract: the ``Network.requestWillBeSent`` handler registered here
is called synchronously from ``CDPTransport._reader_loop`` (the sole
``ws.recv()`` consumer). It MUST be fast: it does only a URL/method prefilter
synchronously and schedules the heavy POST-body parse via
``loop.create_task`` so the reader loop is never blocked on JSON parsing or
hashing of large request bodies.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import unicodedata
from dataclasses import dataclass
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)


# CDP Network.enable parameter for capturing POST bodies. Stress test 2
# verified no truncation up to 2MB with this value.
_MAX_POST_DATA_SIZE = 4 * 1024 * 1024
# Keep a bounded original-response cache for read-only recovery if the
# experimental live-stream CDP command cannot be opened.
_NETWORK_BUFFERS={"maxPostDataSize":_MAX_POST_DATA_SIZE,
                  "maxTotalBufferSize":32*1024*1024,
                  "maxResourceBufferSize":16*1024*1024}
STREAM_OPEN_TIMEOUT=15
BODY_RECOVERY_TIMEOUT=10

# The send endpoint. Note the /f/ prefix (fetch/stream).
_SEND_ENDPOINT_SUFFIX = "/backend-api/f/conversation"

# UUID v4 shape (8-4-4-4-12 hex). Used to validate messages[0].id.
_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I
)


@dataclass
class CaptureResult:
    """The outcome of one capture scope."""

    uuid: str | None = None
    # Why capture failed/succeeded, for metrics/diagnostics.
    reason: str = ""
    # When multiple candidate POSTs matched, this records how we picked.
    candidate_count: int = 0
    request_id: str | None = None


class CaptureScope:
    """Per-send capture scope, armed before ``click_send`` and closed in
    ``finally`` on every terminal path.

    Closing the scope clears the armed state so a late POST from a failed
    send cannot contaminate the next send (failure-mode E). The scope holds
    a future that ``wait_for_captured_uuid`` awaits; the handler resolves it
    when a matching POST is observed or the scope is closed without a match.
    """

    def __init__(
        self,
        listener: IdentityListener,
        expected_text_hash: str,
        conversation_id: str | None,
        target_id: str | None,
        send_sequence_id: int,
        expected_text: str | None = None,
    ) -> None:
        self._listener = listener
        self.expected_text_hash = expected_text_hash
        self.expected_text = normalize_sent_text(expected_text) if expected_text is not None else None
        self.expected_raw_text = expected_text
        self.literal_composer = False
        self.input_integrity_unverified = False
        self.conversation_id = conversation_id
        self.target_id = target_id
        self.send_sequence_id = send_sequence_id
        self._future: asyncio.Future[CaptureResult] | None = None
        self._closed = False
        self.send_posts = 0
        self.observed_request_id: str | None = None
        self.observed_status: int | None = None
        self.observed_retry_after: int | None = None
        self.reformatted_uuid: str | None = None
        self.capture_reason = "no_send_post"
        from .network_reply import NetworkReply
        self.network = NetworkReply(conversation_id)
        self.network_task = None
        from .send_trace import SendTrace
        from .kestrel import active_trace
        trace=active_trace.get() or {}
        self.strict_plain_warning=bool(trace.get("bridge_plain_warning"))
        self.send_trace = SendTrace(trace.get('id'), send_sequence_id)

    def _arm(self) -> None:
        """Resolve the wait future when a result lands or the scope closes."""
        self._future = asyncio.get_event_loop().create_future()

    @property
    def future(self) -> asyncio.Future[CaptureResult] | None:
        return self._future

    def close(self) -> None:
        """Clear armed state. Safe to call multiple times (idempotent)."""
        if self._closed:
            return
        self._closed = True
        # If wait_for_captured_uuid is still awaiting, unblock it with no UUID.
        if self._future is not None and not self._future.done():
            self._future.set_result(CaptureResult(reason="scope_closed"))
        if self.network_task is not None and not self.network_task.done():
            self.network_task.cancel()
        self.send_trace.update(send_posts=self.send_posts, http_status=self.observed_status)
        self.send_trace.close()
        self._listener._clear_active_scope(self)

    def _resolve(self, result: CaptureResult) -> None:
        """Called by the listener when a matching POST is observed."""
        if self._future is not None and not self._future.done():
            self.send_trace.mark('identity_resolved')
            self.send_trace.update(identity_reason=result.reason)
            self._future.set_result(result)


class IdentityListener:
    """Persistent per-target CDP Network listener for client-message-ID capture.

    Owned by ``CDPDriver`` (Layer 2). The driver attaches it on connect/reconnect
    and arms a per-send capture scope before each ``click_send``.

    The listener registers ONE event handler (``Network.requestWillBeSent``)
    on the driver's ``_cdp_event_handlers`` table (the generic dispatch
    mechanism added in Step 1). The handler is non-blocking: it does a fast
    URL/method prefilter and schedules the heavy parse via ``create_task``.
    """

    def __init__(self, driver) -> None:
        self._driver = driver
        self._ready = False
        self._active_scope: CaptureScope | None = None
        self._send_sequence = 0
        # Metrics counters (emitted via structured logs; full metric plumbing
        # comes with the observability pass).
        self.capture_success_count = 0
        self.capture_missed_count = 0
        self.capture_ambiguous_count = 0
        self.fallback_reasons: dict[str, int] = {}
        self.postdata_missing_count = 0
        self.reenabled_count = 0
        self.reconnect_count = 0

    # ── Lifecycle ──────────────────────────────────────────────

    async def attach(self) -> None:
        """Register the event handler and enable the Network domain.

        Called by the driver on connect/reconnect. Idempotent: safe to call
        when already attached (re-registers the handler, re-enables Network).
        """
        d = self._driver
        # Register the handler on the driver's dispatch table.
        d._cdp_event_handlers["Network.requestWillBeSent"] = self._on_request_will_be_sent
        d._cdp_event_handlers["Network.responseReceived"] = self._on_response_received
        d._cdp_event_handlers["Network.dataReceived"] = self._on_data_received
        d._cdp_event_handlers["Network.loadingFailed"] = self._on_loading_failed
        d._cdp_event_handlers["Network.loadingFinished"] = self._on_loading_finished
        # Enable the Network domain with POST-body capture.
        try:
            await d._cdp(
                "Network.enable",
                _NETWORK_BUFFERS,
                timeout=10,
            )
            self._ready = True
            self.reconnect_count += 1
            logger.info("identity_listener_ready (send_seq=%d)", self._send_sequence)
        except Exception as e:
            self._ready = False
            logger.warning("identity_listener_attach_failed: %s", e)

    def detach(self) -> None:
        """Unregister the handler (e.g., on close or before a fresh attach)."""
        d = self._driver
        d._cdp_event_handlers.pop("Network.requestWillBeSent", None)
        d._cdp_event_handlers.pop("Network.responseReceived", None)
        for event in ("Network.dataReceived","Network.loadingFailed","Network.loadingFinished"):
            d._cdp_event_handlers.pop(event,None)
        self._ready = False

    def is_alive(self) -> bool:
        """Health check: is the listener ready to capture?

        This is a liveness signal, not a guarantee that the next POST will be
        captured. The driver calls this before each send and calls
        ``reenable_if_stale`` if False.
        """
        return self._ready

    async def reenable_if_stale(self) -> bool:
        """Idempotently re-enable the Network domain if the listener is stale.

        Returns True if the listener is ready after this call. Used as a
        pre-send health check inside the MutationLock.
        """
        if self._ready:
            return True
        try:
            await self._driver._cdp(
                "Network.enable",
                _NETWORK_BUFFERS,
                timeout=10,
            )
            self._ready = True
            self.reenabled_count += 1
            logger.info("identity_listener_reenabled")
            return True
        except Exception as e:
            self._ready = False
            logger.warning("identity_listener_reenable_failed: %s", e)
            return False

    # ── Per-send capture ───────────────────────────────────────

    def arm_capture_scope(
        self,
        *,
        expected_text_hash: str,
        conversation_id: str | None,
        target_id: str | None,
        expected_text: str | None = None,
    ) -> CaptureScope:
        """Arm a fresh capture scope before ``click_send``.

        The driver calls this inside the MutationLock, after
        ``reenable_if_stale``. The returned scope MUST be closed in ``finally``
        on every terminal path (success, timeout, exception, cancellation).
        """
        self._send_sequence += 1
        scope = CaptureScope(
            listener=self,
            expected_text_hash=expected_text_hash,
            conversation_id=conversation_id,
            target_id=target_id,
            send_sequence_id=self._send_sequence,
            expected_text=expected_text,
        )
        scope._arm()
        # Replace any stale active scope (shouldn't happen if close() is used
        # correctly, but defensive).
        if self._active_scope is not None and not self._active_scope._closed:
            logger.warning(
                "identity_listener: arming new scope while previous is active "
                "(seq=%d); closing stale", self._active_scope.send_sequence_id
            )
            self._active_scope.close()
        self._active_scope = scope
        return scope

    async def wait_for_captured_uuid(self, timeout: float = 5.0) -> str | None:
        """Wait for the armed scope to capture a UUID, or timeout.

        Returns the captured UUID, or None if the scope closed without a
        capture (timeout, scope closed by finally, or no matching POST).
        """
        scope = self._active_scope
        if scope is None or scope.future is None:
            return None
        try:
            result = await asyncio.wait_for(asyncio.shield(scope.future), timeout=timeout)
            if scope is not self._active_scope or scope._closed or scope.send_posts != 1:
                return None
            return result.uuid
        except TimeoutError:
            self.capture_missed_count += 1
            self._record_fallback_reason("capture_timeout")
            logger.info(
                "identity_capture_missed: timeout after %.1fs (seq=%d send_posts=%d reason=%s)",
                timeout, scope.send_sequence_id, scope.send_posts, scope.capture_reason,
            )
            return None

    def _resolve_reformatted(self, scope: CaptureScope) -> None:
        # Same compatibility rule as before, but resolve when BOTH the
        # scoped POST parse and its own HTTP acceptance are available.
        if (scope is self._active_scope and not scope._closed
                and scope.send_posts == 1 and scope.reformatted_uuid
                and scope.observed_request_id
                and scope.observed_status is not None
                and 200 <= scope.observed_status < 300
                and scope.future is not None and not scope.future.done()):
            self.capture_success_count += 1
            scope._resolve(CaptureResult(uuid=scope.reformatted_uuid,
                reason="reformatted_http_accepted", candidate_count=1,
                request_id=scope.observed_request_id))
            logger.info("identity_capture: one send POST returned HTTP %d (seq=%d request_id=%s)",
                        scope.observed_status, scope.send_sequence_id, scope.observed_request_id)

    def _clear_active_scope(self, scope: CaptureScope) -> None:
        """Internal: called by CaptureScope.close() to clear the active ref."""
        if self._active_scope is scope:
            self._active_scope = None

    def _record_fallback_reason(self, reason: str) -> None:
        self.fallback_reasons[reason] = self.fallback_reasons.get(reason, 0) + 1

    # ── Event handler (non-blocking) ────────────────────────────

    def _on_request_will_be_sent(self, msg: dict) -> None:
        """``Network.requestWillBeSent`` handler.

        Called SYNCHRONOUSLY from the reader loop. MUST be fast. Does only
        a URL/method prefilter; if promising, schedules the heavy parse via
        ``create_task`` so the reader loop is never blocked.
        """
        from .navigation_watch import observe
        observe(self._driver,msg,"request")
        scope = self._active_scope
        if scope is None or scope._closed:
            return  # no capture armed
        try:
            params = msg.get("params") or {}
            req = params.get("request") or {}
            url = req.get("url") or ""
            method = req.get("method") or ""
            # Fast prefilter: only POST to the send endpoint.
            endpoint = urlsplit(url)
            if (method != "POST" or endpoint.netloc != "chatgpt.com"
                    or endpoint.scheme != "https"
                    or endpoint.path.rstrip("/") != _SEND_ENDPOINT_SUFFIX):
                return
            scope.send_posts += 1
            if scope.send_posts == 1:
                scope.observed_request_id = params.get("requestId")
                scope.send_trace.mark('post_seen')
                from .send_trace import number
                scope.send_trace.update(post_cdp_timestamp=number(params.get('timestamp')))
                wall=number(params.get('wallTime'))
                if wall is not None and 0 <= wall <= 10**11:
                    scope.send_trace.update(post_browser_wall_ms=round(wall*1000,3))
            else:
                scope.capture_reason = "multiple_send_posts"
                scope.network.fail("multiple_send_posts")
                scope._resolve(CaptureResult(reason="multiple_send_posts", candidate_count=scope.send_posts))
                return
            scope.capture_reason = "processing"
            # Promising — schedule the heavy parse off the reader loop.
            loop = asyncio.get_event_loop()
            loop.create_task(self._process_send_post(scope, msg, url))
        except Exception:
            # Never let handler errors escape into the reader loop.
            logger.exception("identity_listener: handler error in prefilter")

    def _on_response_received(self, msg: dict) -> None:
        from .navigation_watch import observe
        observe(self._driver,msg,"response")
        scope = self._active_scope
        if not scope or scope._closed or not scope.observed_request_id:
            return
        params = msg.get("params") or {}
        if params.get("requestId") == scope.observed_request_id:
            scope.send_trace.mark('http_headers')
            if scope.send_trace.enabled:
                from .send_trace import number
                response=params.get("response") or {}
                timing=response.get("timing") or {}
                scope.send_trace.update(headers_cdp_timestamp=number(params.get("timestamp")))
                for key in ("dnsStart","dnsEnd","connectStart","connectEnd","sslStart","sslEnd",
                            "sendStart","sendEnd","receiveHeadersStart","receiveHeadersEnd"):
                    value=number(timing.get(key))
                    if value is not None and 0 <= value <= 10**8:
                        scope.send_trace.update(**{"cdp_"+key:round(value,3)})
            status = (params.get("response") or {}).get("status")
            if isinstance(status, (int,float)):
                scope.observed_status = status
            if status==429:
                from .navigation_watch import retry_seconds
                scope.observed_retry_after=retry_seconds((params.get("response") or {}).get("headers"))
                scope.send_trace.update(upstream_retry_after=scope.observed_retry_after)
            self._resolve_reformatted(scope)
            mime = (params.get("response") or {}).get("mimeType","")
            if (scope.send_posts == 1 and status == 200 and mime.startswith("text/event-stream")
                    and not scope.network.opening and not scope.network.started):
                scope.network.opening = True
                scope.network_task = asyncio.create_task(self._open_network_stream(scope,params["requestId"]))
            elif status != 200:
                scope.capture_reason = "upstream_http_status"
                scope.network.fail("upstream_http_status")
                scope._resolve(CaptureResult(reason="upstream_http_status", request_id=scope.observed_request_id))

    async def _open_network_stream(self, scope, request_id):
        import time
        from .network_reply import MAX_BYTES
        d=self._driver
        n=scope.network
        socket=d._ws
        def same():
            return (not scope._closed and scope is self._active_scope
                    and d._ws is socket and d.is_connected and d._target_id==scope.target_id
                    and scope.observed_request_id==request_id and scope.send_posts==1
                    and scope.observed_status==200)
        if not same():
            n.fail("network_identity_unverified")
            return
        started=time.monotonic()
        try:
            scope.send_trace.mark("sse_open_start")
            result=await d._cdp("Network.streamResourceContent",{"requestId":request_id},
                                timeout=STREAM_OPEN_TIMEOUT,_retry=False)
            if not same():
                if not scope._closed:n.fail("network_identity_unverified")
                return
            if isinstance(result,dict) and isinstance(result.get("result"),dict) and "error" not in result:
                n.started=True
                scope.send_trace.mark("sse_open_end")
                scope.send_trace.update(sse_capture_source="live")
                buffered=result["result"].get("bufferedData")
                scope.send_trace.update(sse_open_buffered_base64_chars=len(buffered) if isinstance(buffered,str) else 0,
                                        sse_pending_frames=len(n.pending))
                n.feed_b64(buffered)
                for data in n.pending:n.feed_b64(data)
                n.pending.clear()
                n.pending_bytes=0
                if n.loading_finished and not n.done:n.fail("stream_ended_without_done")
                n.changed.set()
                return
            reason="cdp_protocol_error"
        except TimeoutError:
            reason="cdp_open_timeout"
        except Exception:
            reason="cdp_transport_error"
        scope.send_trace.update(sse_open_failure=reason,
            sse_open_failure_ms=round((time.monotonic()-started)*1000,3))
        logger.warning("SSE_OPEN_FAILED request_id=%s network_request_id=%s reason=%s elapsed_ms=%.1f",
                       scope.send_trace.request_id,request_id,reason,(time.monotonic()-started)*1000)
        # A timed-out CDP command may still have enabled streaming. Do not
        # concatenate its unanchored pending fragments or issue it again.
        # Read the complete cached body once, only after loadingFinished.
        # Never submit another prompt, navigate, or reconnect.
        if not same() or n.failed:
            if not scope._closed:n.fail("network_identity_unverified")
            return
        n.body_recovery=True
        n.pending.clear()
        n.pending_bytes=0
        try:
            async with asyncio.timeout(BODY_RECOVERY_TIMEOUT):
                await n.loading_event.wait()
                if not same() or n.failed or not n.loading_finished:return
                result=await d._cdp("Network.getResponseBody",{"requestId":request_id},
                                    timeout=BODY_RECOVERY_TIMEOUT,_retry=False)
                if not same():
                    if not scope._closed:n.fail("network_identity_unverified")
                    return
                body=result.get("result") if isinstance(result,dict) and "error" not in result else None
                if not isinstance(body,dict) or not isinstance(body.get("body"),str) or type(body.get("base64Encoded")) is not bool:
                    n.fail("stream_capture_unavailable")
                    return
                raw=body["body"]
                max_encoded=((MAX_BYTES+2)//3)*4 if body["base64Encoded"] else MAX_BYTES
                if len(raw)>max_encoded:
                    n.fail("stream_size_limit")
                    return
                # Pristine parser: no partial body was ever delivered.
                if n.bytes or n.started or n.failed:
                    n.fail("network_identity_unverified")
                    return
                n.started=True
                scope.send_trace.update(sse_capture_source="cached_body")
                if body["base64Encoded"]:n.feed_b64(raw)
                else:n.feed(raw.encode("utf-8"))
                if not n.done and not n.failed:n.fail("stream_ended_without_done")
                logger.info("SSE_BODY_RECOVERY request_id=%s network_request_id=%s done=%s bytes=%s",
                            scope.send_trace.request_id,request_id,n.done,n.bytes)
        except TimeoutError:
            n.fail("stream_capture_timeout")
        except Exception:
            n.fail("stream_capture_failed")
        finally:
            n.changed.set()

    def _network_scope(self,msg):
        scope=self._active_scope
        if scope is None or scope._closed or scope.send_posts != 1:
            return None
        if (msg.get("params") or {}).get("requestId") != scope.observed_request_id:
            return None
        return scope

    def _on_data_received(self,msg):
        scope=self._network_scope(msg)
        if scope is None: return
        data=msg["params"].get("data")
        if not data: return
        scope.send_trace.mark("first_cdp_data")
        n=scope.network
        if n.started:
            if n.done or n.failed:return
            n.note_data_frame(msg["params"].get("timestamp"))
            n.feed_b64(data)
            return True
        elif n.opening and not n.body_recovery:
            n.pending_bytes+=len(data)
            if n.pending_bytes>24*1024*1024:
                n.fail("stream_size_limit")
                return
            n.pending.append(data)

    def _on_loading_failed(self,msg):
        scope=self._network_scope(msg)
        if scope is not None:
            scope.network.fail("network_loading_failed")
            scope.network.loading_event.set()

    def _on_loading_finished(self,msg):
        scope=self._network_scope(msg)
        if scope is not None:
            scope.network.loading_finished = True
            scope.network.loading_event.set()
            if scope.network.started and not scope.network.done:
                scope.network.fail("stream_ended_without_done")

    async def _process_send_post(self, scope: CaptureScope, msg: dict, url: str) -> None:
        """Heavy parse + validation, scheduled off the reader loop.

        Validates the POST belongs to this send (failure-mode B), extracts
        the UUID, and resolves the scope's future.
        """
        try:
            params = msg.get("params") or {}
            req = params.get("request") or {}
            request_id = params.get("requestId")
            scope.send_trace.mark('parse_start')
            post_data = req.get("postData")
            scope.send_trace.update(postdata_inline=bool(post_data))

            if not post_data:
                # Failure-mode C: postData absent → try getRequestPostData once.
                self.postdata_missing_count += 1
                scope.send_trace.mark('postdata_fetch_start')
                post_data = await self._fetch_post_data(request_id)
                scope.send_trace.mark('postdata_fetch_end')
                if not post_data:
                    scope.capture_reason = "postdata_missing"
                    self._record_fallback_reason("postdata_missing")
                    return  # leave scope open; a later POST may match

            # Parse + validate.
            try:
                scope.send_trace.mark('json_parse_start')
                parsed = json.loads(post_data)
                scope.send_trace.mark('json_parse_end')
            except (json.JSONDecodeError, TypeError) as e:
                scope.capture_reason = "postdata_unparseable"
                self._record_fallback_reason("postdata_unparseable")
                logger.debug("identity_capture: post_data not JSON: %s", e)
                return

            # Failure-mode B: validate the POST belongs to this send.
            scope.capture_reason = "unexpected_payload"
            action = parsed.get("action")
            if action != "next":
                return  # not a user send (could be a regenerate/edit/etc.)
            messages = parsed.get("messages") or []
            if not messages:
                return
            m0 = messages[0]
            author = (m0.get("author") or {}).get("role")
            if author != "user":
                return
            uuid = m0.get("id")
            if not uuid or not _UUID_RE.match(str(uuid)):
                scope.capture_reason = "uuid_invalid"
                self._record_fallback_reason("uuid_invalid")
                return
            # conversation_id match if known.
            body_conv_id = parsed.get("conversation_id")
            if scope.conversation_id and body_conv_id and body_conv_id != scope.conversation_id:
                scope.capture_reason = "conversation_mismatch"
                return
            # text-hash match if available (failure-mode D: multiple POSTs).
            parts = (m0.get("content") or {}).get("parts") or []
            body_text = "\n".join(str(p) for p in parts if isinstance(p, str))
            if scope is not self._active_scope or scope._closed or scope.send_posts != 1:
                return
            scope.send_trace.mark('hash_start')
            actual = normalize_sent_text(body_text)
            if not actual.strip():
                scope.capture_reason = "missing_user_text"
                return
            literal_match=None
            if scope.literal_composer:
                from .literal_composer import match_post,post_diagnostics
                literal_match=match_post(scope.expected_raw_text,body_text,parts)
                scope.send_trace.update(literal_post_match=literal_match or "mismatch",
                                        **post_diagnostics(scope.expected_raw_text,body_text))
            matched = bool(literal_match) if scope.literal_composer else hash_sent_text(body_text) == scope.expected_text_hash
            scope.send_trace.mark('hash_end')
            if scope.strict_plain_warning and (body_text!=scope.expected_raw_text or parts!=[scope.expected_raw_text]):
                scope.input_integrity_unverified=True
                scope.capture_reason="input_guard_plain_warning_mismatch"
                scope._resolve(CaptureResult(reason=scope.capture_reason,request_id=request_id))
                return
            # InputGuard checks the original protocol without the editor's
            # Unicode/whitespace normalization. Do not repair or silently
            # reinterpret altered caller data.
            from .input_guard import assess, mode, escape_diagnostics, serializer_diagnostics
            input_mode=mode()
            integrity={"input_guard_status":"exact"} if literal_match or body_text==scope.expected_raw_text else {}
            if scope.literal_composer and not literal_match:
                # The actual POST was already attempted. Never accept a
                # rewritten literal or replay it automatically.
                integrity={"input_guard_status":"literal_mismatch"}
            if not integrity and input_mode!="off":
                integrity=assess(scope.expected_raw_text,body_text)
                if integrity.get("input_guard_status") in ("invalid_json","changed_json"):
                    integrity.update(escape_diagnostics(scope.expected_raw_text,body_text))
                    integrity.update(serializer_diagnostics(scope.expected_raw_text,body_text))
            scope.send_trace.update(input_guard_mode=input_mode,**integrity)
            state=integrity.get("input_guard_status")
            # A corrupted initial catalog must never be treated as a verified
            # catalog on later turns. A successful format repair cannot erase
            # the earlier integrity failure.
            if state in ("invalid_json","changed_json","size_limit","literal_mismatch"):
                scope.input_integrity_unverified=True
                from .kestrel import active_trace
                trace=active_trace.get()
                if trace is not None:
                    trace["bridge_catalog_input_unverified"]=True
            scope.send_trace.update(hash_match=matched, post_text_chars=len(body_text),
                post_text_parts=sum(isinstance(p,str) for p in parts),post_text_bytes=len(body_text.encode("utf-8")),
                post_body_bytes=len(post_data.encode("utf-8")))
            if state=="literal_mismatch" or (input_mode=="strict" and state in ("invalid_json","changed_json","size_limit")):
                scope.capture_reason="input_guard_"+state
                scope._resolve(CaptureResult(reason=scope.capture_reason,request_id=request_id))
                return
            # Keep the existing scoped HTTP-accepted fallback in audit mode.
            # A diagnostic classification never weakens network identity.
            if not matched:
                expected = scope.expected_text
                if expected is None:
                    scope.capture_reason = "text_mismatch"
                    return
                expected = expected.strip()
                actual = actual.strip()
                if actual != expected:
                    difference = next(
                        (index for index, (left, right) in enumerate(zip(expected, actual))
                         if left != right), min(len(expected), len(actual)),
                    )
                    scope.send_trace.mismatch(expected,actual,difference)
                    scope.send_trace.mark('parse_end')
                    if request_id and request_id == scope.observed_request_id:
                        scope.reformatted_uuid = str(uuid)
                    scope.capture_reason = (
                        f"text_mismatch expected_chars={len(expected)} actual_chars={len(actual)} "
                        f"first_difference={difference}"
                    )
                    self._resolve_reformatted(scope)
                    return
                logger.info("identity_capture: matched after trimming outer whitespace (seq=%d)",
                            scope.send_sequence_id)

            scope.send_trace.mark('parse_end')
            self.capture_success_count += 1
            scope._resolve(CaptureResult(
                uuid=uuid,
                reason="matched",
                candidate_count=1,
                request_id=request_id,
            ))
            logger.info(
                "identity_capture_success: uuid=%s seq=%d",
                uuid, scope.send_sequence_id,
            )
        except Exception:
            logger.exception("identity_listener: error processing send POST")
        finally:
            scope.send_trace.mark("parse_end")

    async def _fetch_post_data(self, request_id: str | None) -> str | None:
        """Failure-mode C: try Network.getRequestPostData if postData absent."""
        if not request_id:
            return None
        try:
            result = await self._driver._cdp(
                "Network.getRequestPostData",
                {"requestId": request_id},
                timeout=10,
            )
            return (result.get("result") or {}).get("postData")
        except Exception as e:
            logger.debug("identity_capture: getRequestPostData failed: %s", e)
            return None


def normalize_sent_text(text: str) -> str:
    """Apply the same text representation normalization as the editor check."""
    return unicodedata.normalize("NFC", text.replace("\r\n", "\n")
                                 .replace("\r", "\n").replace("\u00a0", " "))


def hash_sent_text(text: str) -> str:
    return hashlib.sha256(normalize_sent_text(text).encode("utf-8")).hexdigest()
