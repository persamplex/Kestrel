"""Bounded admission and privacy-preserving per-request latency telemetry."""
import asyncio
import contextvars
import logging
import math
import os
import time
import uuid
from . import __version__
from collections import Counter, deque
from contextlib import asynccontextmanager
from aiohttp import web

logger = logging.getLogger(__name__)
active_trace = contextvars.ContextVar("kestrel_trace", default=None)


def mark(name, replace=False):
    trace = active_trace.get()
    if trace is not None and not trace.get("closed"):
        if replace:
            trace["marks"][name] = time.monotonic()
        else:
            trace["marks"].setdefault(name, time.monotonic())


def mark_observed(name, observed_at):
    trace = active_trace.get()
    if trace is None or trace.get("closed"):
        return
    if isinstance(observed_at, (int, float)) and trace["marks"]["received"] <= observed_at <= time.monotonic():
        trace["marks"].setdefault(name, observed_at)


def count_cdp(method=None):
    trace = active_trace.get()
    if trace is not None and not trace.get("closed"):
        trace["cdp_calls"] += 1
        if method:
            trace["methods"][method] += 1


def record_wire_timing(label, timing):
    trace = active_trace.get()
    if trace is None or trace.get("closed"):
        return
    # Bounded fixed labels; never record commands, text, URLs or coordinates.
    if label not in ("mousePressed", "mouseReleased", "mouseMoved", "insertText", "evaluate", "keyEvent"):
        return
    buckets = trace.setdefault("wire", {})
    bucket = buckets.setdefault(label, {"n": 0, "total_ms": 0.0, "send_ms": 0.0,
                                        "response_ms": 0.0, "resume_ms": 0.0, "overlap_ms": 0.0})
    bucket["n"] += 1
    for key in ("total_ms", "send_ms", "response_ms", "resume_ms", "overlap_ms"):
        bucket[key] += timing[key]


class QueueDeadline(Exception):
    pass


@asynccontextmanager
async def queue_slot(lock, seconds):
    try:
        async with asyncio.timeout(seconds):
            await lock.acquire()
    except TimeoutError as exc:
        raise QueueDeadline("Local request queue deadline exceeded; message not submitted") from exc
    try:
        yield
    finally:
        lock.release()


def bounded_int(name, default, low, high):
    value = int(os.getenv(name, str(default)))
    if not low <= value <= high:
        raise ValueError(f"{name} must be between {low} and {high}")
    return value


class Runtime:
    def __init__(self, check_auth):
        self.check_auth = check_auth
        self.limit = bounded_int("KESTREL_MAX_INFLIGHT", 8, 1, 128)
        self.queue_seconds = bounded_int("KESTREL_QUEUE_SECONDS", 30, 1, 600)
        self.inflight = 0
        self.rejected = 0
        self.status = Counter()
        self.samples = deque(maxlen=256)

    @web.middleware
    async def middleware(self, request, handler):
        if request.method != "POST" or request.path not in ("/v1/chat/completions", "/chat/completions"):
            return await handler(request)
        if (error := self.check_auth(request)) is not None:
            return error
        if self.inflight >= self.limit:
            self.rejected += 1
            self.status["queue_full"] += 1
            return web.json_response({"error":{"message":"Local queue capacity reached; message not submitted","code":"queue_full","type":"server_error"}}, status=503, headers={"x-should-retry":"false"})
        trace = {"id":uuid.uuid4().hex, "marks":{"received":time.monotonic()}, "cdp_calls":0, "methods":Counter()}
        token = active_trace.set(trace)
        self.inflight += 1
        status = "exception"
        try:
            response = await handler(request)
            status = "stream_error" if response.get("send_failed", False) else str(response.status)
            if not response.prepared:
                response.headers["X-Request-ID"] = trace["id"]
            return response
        except asyncio.CancelledError:
            status = "cancelled"
            raise
        finally:
            mark("finished")
            trace["closed"] = True
            stamps = trace["marks"]
            pairs = {
                "total_ms":("received","finished"),
                "queue_ms":("queue_enter","local_lock"),
                "mutation_lock_ms":("local_lock","lock_acquired"),
                "recovery_ms":("recovery_start","recovery_end"),
                "navigation_ms":("navigation_start","navigation_end"),
                "validation_ms":("validation_start","validation_end"),
                "submit_ms":("send_start","submitted"),
                "send_baseline_ms":("send_start","baseline_end"),
                "listener_health_ms":("baseline_end","listener_end"),
                "fallback_anchor_ms":("listener_end","anchor_end"),
                "composer_total_ms":("composer_start","composer_end"),
                "composer_focus_ms":("composer_start","focus_end"),
                "composer_insert_ms":("focus_end","insert_end"),
                "composer_verify_ms":("insert_end","verify_end"),
                "send_button_ready_ms":("click_start","send_button_ready"),
                "send_dispatch_ms":("send_button_ready","submitted"),
                "send_press_ms":("send_mousePressed_start","send_mousePressed_end"),
                "send_release_ms":("send_mouseReleased_start","send_mouseReleased_end"),
                "capture_scope_wait_ms":("submitted","capture_wait_end"),
                "button_to_identity_ms":("send_button_ready","identity_matched"),
                "identity_to_dispatch_end_ms":("identity_matched","submitted"),
                "identity_to_first_content_ms":("identity_matched","first_content"),
                "ack_ms":("submitted","acknowledged"),
                "ttft_ms":("received","first_content"),
                "generation_observed_ms":("first_content","last_content"),
                "completion_observed_ms":("submitted","finished"),
                "observer_wait_ms":("observer_start","first_content"),
                "observer_total_ms":("observer_start","observer_end"),
                "post_ack_ms":("acknowledged","first_content"),
                "finalization_ms":("last_content","finished"),
            }
            sample = {k:round((stamps[b]-stamps[a])*1000,3) for k,(a,b) in pairs.items() if a in stamps and b in stamps}
            sample.update(cdp_calls=trace["cdp_calls"], status=status, cdp_methods=dict(trace["methods"]))
            if trace.get("wire"):
                sample["cdp_wire"] = {label:{key:round(value,3) for key,value in bucket.items()}
                                      for label,bucket in trace["wire"].items()}
            self.samples.append(sample)
            self.status[status] += 1
            self.inflight -= 1
            active_trace.reset(token)
            logger.info("Kestrel request id=%s timings=%s",trace["id"],sample)

    async def headers(self, request, response):
        trace = active_trace.get()
        if trace is not None:
            response.headers["X-Request-ID"] = trace["id"]

    async def metrics(self, request):
        if (error := self.check_auth(request)) is not None:
            return error
        successful = [s for s in self.samples if s["status"] == "200"]
        summary = {}
        for k in ("total_ms","queue_ms","mutation_lock_ms","recovery_ms","navigation_ms","validation_ms","submit_ms","ack_ms","ttft_ms","generation_observed_ms","completion_observed_ms","finalization_ms","observer_wait_ms","observer_total_ms","post_ack_ms","send_baseline_ms","listener_health_ms","fallback_anchor_ms","composer_total_ms","composer_focus_ms","composer_insert_ms","composer_verify_ms","send_button_ready_ms","send_dispatch_ms","send_press_ms","send_release_ms","capture_scope_wait_ms","button_to_identity_ms","identity_to_first_content_ms","cdp_calls"):
            values = sorted(s[k] for s in successful if k in s)
            if values:
                summary[k] = {"n":len(values),"p50":values[math.ceil(.5*len(values))-1],"p95":values[math.ceil(.95*len(values))-1]}
        methods = Counter()
        for sample in successful:
            methods.update(sample.get("cdp_methods", {}))
        return web.json_response({"version":"kestrel-"+__version__,"cdp_methods_window":dict(methods),"inflight":self.inflight,"limit":self.limit,"queue_timeout_seconds":self.queue_seconds,"rejected":self.rejected,"statuses":dict(self.status),"window":len(self.samples),"success_latency":summary})
