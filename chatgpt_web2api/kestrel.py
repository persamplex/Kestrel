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


def count_cdp(method=None):
    trace = active_trace.get()
    if trace is not None and not trace.get("closed"):
        trace["cdp_calls"] += 1
        if method:
            trace["methods"][method] += 1


class QueueDeadline(Exception):
    pass


@asynccontextmanager
async def queue_slot(lock, seconds):
    try:
        async with asyncio.timeout(seconds):
            await lock.acquire()
    except TimeoutError as exc:
        mark("queue_expired")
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
        self.dispatcher_status = None
        self.execution_mode = "serialized"
        self.browser_workers = 1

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
                "dispatcher_wait_ms":("queue_enter","dispatcher_admitted"),
                "post_pool_queue_ms":("pool_acquire_end","local_lock"),
                "queue_timeout_ms":("queue_enter","queue_expired"),
                "mutation_lock_ms":("local_lock","lock_acquired"),
                "recovery_ms":("recovery_start","recovery_end"),
                "navigation_ms":("navigation_start","navigation_end"),
                "validation_ms":("validation_start","validation_end"),
                "submit_ms":("send_start","submitted"),
                "request_to_send_ms":("received","submitted"),
                "pool_acquire_ms":("pool_acquire_start","pool_acquire_end"),
                "foreground_wait_ms":("foreground_wait_start","foreground_wait_end"),
                "foreground_activation_ms":("foreground_wait_end","foreground_ready"),
                "foreground_probe_ms":("foreground_probe_start","foreground_probe_end"),
                "foreground_switch_ms":("foreground_switch_start","foreground_switch_end"),
                "foreground_focus_ms":("foreground_focus_start","foreground_focus_end"),
                "foreground_verify_ms":("foreground_verify_start","foreground_verify_end"),
                "send_ready_ms":("send_ready_start","send_ready_end"),
                "send_dispatch_ms":("send_dispatch_start","send_dispatch_end"),
                "baseline_ms":("send_start","baseline_end"),
                "listener_check_ms":("baseline_end","listener_check_end"),
                "anchor_ms":("listener_check_end","anchor_end"),
                "composer_input_ms":("anchor_end","composer_input_end"),
                "guard_ms":("guard_start","guard_end"),
                "send_click_ms":("guard_end","submitted"),
                "send_to_first_content_ms":("submitted","first_content"),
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
        for k in ("total_ms","queue_ms","dispatcher_wait_ms","post_pool_queue_ms","mutation_lock_ms","recovery_ms","navigation_ms","validation_ms","submit_ms","request_to_send_ms","pool_acquire_ms","foreground_wait_ms","foreground_activation_ms","foreground_probe_ms","foreground_switch_ms","foreground_focus_ms","foreground_verify_ms","send_ready_ms","send_dispatch_ms","baseline_ms","listener_check_ms","anchor_ms","composer_input_ms","guard_ms","send_click_ms","send_to_first_content_ms","ack_ms","ttft_ms","generation_observed_ms","completion_observed_ms","finalization_ms","observer_wait_ms","observer_total_ms","post_ack_ms","cdp_calls"):
            values = sorted(s[k] for s in successful if k in s)
            if values:
                summary[k] = {"n":len(values),"p50":values[math.ceil(.5*len(values))-1],"p95":values[math.ceil(.95*len(values))-1]}
        methods = Counter()
        for sample in successful:
            methods.update(sample.get("cdp_methods", {}))
        dispatcher = self.dispatcher_status() if self.dispatcher_status else None
        return web.json_response({"version":"kestrel-"+__version__,"cdp_methods_window":dict(methods),"inflight":self.inflight,"limit":self.limit,"browser_workers_per_process":self.browser_workers,"execution_mode":self.execution_mode,**({"dispatcher":dispatcher} if dispatcher else {}),"queue_timeout_seconds":self.queue_seconds,"rejected":self.rejected,"statuses":dict(self.status),"window":len(self.samples),"success_latency":summary})
