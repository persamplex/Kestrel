"""Bounded admission and privacy-preserving per-request latency telemetry."""
import asyncio
import contextvars
import logging
import json
import math
import os
import time
import uuid
from . import __version__
from collections import Counter, deque
from contextlib import asynccontextmanager, contextmanager
from aiohttp import web

logger = logging.getLogger(__name__)
active_trace = contextvars.ContextVar("kestrel_trace", default=None)

def live_log(request_id, event, **fields):
    if os.getenv("KESTREL_LIVE_LOG","1") != "1":
        return
    try:
        import re
        def clean(v):
            if isinstance(v,dict):
                return {k:("[REDACTED]" if re.search(r"authorization|cookie|password|api[_-]?key|access[_-]?token|refresh[_-]?token|secret",str(k),re.I) else clean(x)) for k,x in v.items()}
            if isinstance(v,list): return [clean(x) for x in v]
            if isinstance(v,str):
                return re.sub(r"(?i)Bearer [A-Za-z0-9._~+/-]+|sk-[A-Za-z0-9_-]{12,}", "[REDACTED]", v)
            return v
        logger.info("LIVE %s",json.dumps(clean({"ts":time.time(),"request_id":request_id,"event":event,**fields}),ensure_ascii=False,separators=(",",":")))
    except Exception:
        logger.warning("Live log encoding failed")

def live_payload(request_id,event,data):
    if data is None: return
    try:
        if isinstance(data,bytes): data=data.decode("utf-8",errors="replace")
        if isinstance(data,str):
            try: data=json.loads(data)
            except ValueError: pass
        live_log(request_id,event,body=data)
    except Exception:
        logger.warning("Live payload unavailable")

def record_request_shape(body):
    trace=active_trace.get()
    if trace is None or trace.get("closed") or "request_shape" in trace:return
    try:
        from .api_audit import request_shape
        trace["request_shape"]=request_shape(body)
        logger.info("API request id=%s route=%s shape=%s",trace["id"],
                    trace.get("route","chat"),json.dumps(trace["request_shape"],ensure_ascii=True,separators=(",",":")))
    except Exception:
        # Diagnostics must not change request processing or expose input.
        logger.warning("API request shape unavailable")

def audit_event(event, **fields):
    """Fixed internal event labels and metadata only; never raw payloads."""
    trace=active_trace.get()
    if trace is None or trace.get("closed"):return
    live_log(trace["id"],event,**fields)
    logger.info("API event id=%s event=%s details=%s",trace["id"],event,
                json.dumps(fields,ensure_ascii=True,separators=(",",":")))

def _audit_response(response):
    try:
        from .api_audit import error_fields
        return error_fields(response)
    except Exception:
        return {}

def _api_route(request):
    path=request.path
    if path in {"/v1/chat/completions","/chat/completions","/v1/responses","/v1/conversations/prepare",
                "/v1/models","/v1/projects","/metrics","/health","/ready","/live","/"}:
        return path
    if path.startswith("/v1/models/"):return "/v1/models/{model}"
    return None

def mark(name, replace=False):
    trace = active_trace.get()
    if trace is not None and not trace.get("closed"):
        attempt=trace.get("_bridge_active_attempt")
        if attempt is not None and name in ("send_start","submitted","acknowledged"):
            attempt["submission_state"]={"send_start":"uncertain","submitted":"submitted","acknowledged":"acknowledged"}[name]
        if name not in trace["marks"] and name != "last_content":
            live_log(trace["id"],name,elapsed_ms=round((time.monotonic()-trace["marks"]["received"])*1000,3))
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


def record_cdp_timing(method, stats, outcome):
    trace = active_trace.get()
    if trace is None or trace.get("closed"):
        return
    timings = trace.setdefault("cdp_timings", {})
    if method not in timings and len(timings) >= 64:
        method = "other"
    row = timings.setdefault(method, {"attempts": 0, "ok": 0, "errors": 0,
        "ws_send_ms": 0.0, "response_wait_ms": 0.0, "caller_resume_ms": 0.0,
        "response_count": 0, "total_ms": 0.0, "max_total_ms": 0.0})
    end = time.monotonic_ns()
    start = stats["start"]
    total = max(0, end - start) / 1e6
    row["attempts"] += 1
    row["ok" if outcome == "ok" else "errors"] += 1
    if outcome != "ok":
        trace["cdp_error_count"] = trace.get("cdp_error_count",0)+1
        errors = trace.setdefault("cdp_errors",[])
        # Fixed, non-content labels only; never CDP parameters or error text.
        if len(errors)<8:
            stages = ("received","recovery_start","navigation_start","validation_start",
                      "send_start","guard_start","send_ready_start","send_dispatch_start",
                      "submitted","acknowledged","observer_start","observer_end")
            stamps = trace["marks"]
            stage = max((x for x in stages if x in stamps),key=stamps.get,default="received")
            errors.append({"method":method,"kind":outcome,"stage":stage,"ms":round(total,3)})
    row["total_ms"] += total
    row["max_total_ms"] = max(row["max_total_ms"], total)
    sent = stats.get("sent")
    resolved = stats.get("resolved")
    if sent is not None:
        row["ws_send_ms"] += max(0, sent - start) / 1e6
    if sent is not None and resolved is not None:
        row["response_count"] += 1
        row["response_wait_ms"] += max(0, resolved - sent) / 1e6
        row["caller_resume_ms"] += max(0, end - max(resolved, sent)) / 1e6


def mark_label(name,value):
    trace=active_trace.get()
    allowed={"ack_source":{"identity","dom","anchored_turn"},
             "fresh_view_path":{"verified_blank","draft_recovered"},
             "timeout_stage":{"pool_acquire","recovery","navigation","validation","composer_input","send_dispatch","send_confirmation","finalization","stream_write"}}
    if trace is not None and not trace.get("closed") and value in allowed.get(name,set()):
        trace.setdefault("labels",{})[name]=value


def record_numeric_phase(name,value):
    trace=active_trace.get()
    allowed={"send_dom_roundtrip_ms","send_dom_js_ms","send_dom_check_ms","send_dom_click_ms",
             "send_dom_outside_js_ms","send_dom_before_js_ms","send_dom_after_js_ms"}
    if (trace is not None and not trace.get("closed") and name in allowed
            and type(value) in (int,float) and math.isfinite(value) and value>=0):
        trace.setdefault("phase_ms",{})[name]=value


@contextmanager
def measure_phase(name):
    """Accumulate elapsed times for fixed internal phase names, including failures."""
    trace = active_trace.get()
    started = time.monotonic()
    try:
        yield
    finally:
        if trace is not None and not trace.get("closed"):
            phases = trace.setdefault("phase_ms", {})
            phases[name] = phases.get(name, 0.0) + (time.monotonic() - started) * 1000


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
        route=_api_route(request)
        if request.method != "POST" or route not in ("/v1/chat/completions","/chat/completions","/v1/responses"):
            if route is None:return await handler(request)
            started=time.monotonic()
            response=await handler(request)
            # Avoid repetitive successful health/metrics probes. No URLs,
            # query strings, headers, response bodies, or caller addresses.
            if route not in ("/health","/ready","/live","/metrics","/") or response.status>=400:
                logger.info("API access route=%s method=%s status=%s elapsed_ms=%.3f error=%s",
                            route,request.method,response.status,(time.monotonic()-started)*1000,
                            json.dumps(_audit_response(response),ensure_ascii=True))
            return response
        request_id=uuid.uuid4().hex
        live_log(request_id,"incoming",route=route,method=request.method)
        if (error := self.check_auth(request)) is not None:
            error.headers["X-Request-ID"]=request_id
            live_log(request_id,"rejected",status=error.status,reason="authentication")
            logger.info("API rejected id=%s route=%s status=%s reason=authentication",request_id,route,error.status)
            return error
        from pathlib import Path
        runtime=os.getenv("RUNTIME_DIRECTORY")
        if runtime and (Path(runtime)/"engine-paused").exists():
            live_log(request_id,"rejected",status=503,reason="engine_paused")
            return web.json_response({"error":{"message":"Engine paused for manual browser use","type":"server_error","code":"engine_paused","request_id":request_id}},status=503,headers={"X-Request-ID":request_id,"x-should-retry":"false"})
        if self.inflight >= self.limit:
            self.rejected += 1
            self.status["queue_full"] += 1
            live_log(request_id,"rejected",status=503,reason="queue_full")
            logger.info("API rejected id=%s route=%s status=503 reason=queue_full",request_id,route)
            return web.json_response({"error":{"message":"Local queue capacity reached; message not submitted","code":"queue_full","type":"server_error"}}, status=503, headers={"x-should-retry":"false","X-Request-ID":request_id})
        trace = {"id":request_id, "route":route, "marks":{"received":time.monotonic()}, "cdp_calls":0, "methods":Counter()}
        token = active_trace.set(trace)
        self.inflight += 1
        status = "exception"
        response = None
        audit_event("received",route=route,body_bytes=request.content_length)
        try:
            if os.getenv("KESTREL_LOG_REQUEST_BODY","1") == "1":
                live_payload(request_id,"request_body",await request.read())
            response = await handler(request)
            pending=response.get("bridge_pending_sse")
            if os.getenv("KESTREL_LOG_RESPONSE_BODY","1") == "1":
                early = response.pop("bridge_live_log",None)
                truncated = response.pop("bridge_live_log_truncated",False)
                if early is not None and pending is not None:
                    if truncated:
                        audit_event("response_body_log_truncated",live_prefix_bytes=len(early))
                    live_payload(request_id,"response_body",bytes(early)+pending)
                else:
                    live_payload(request_id,"response_body",pending if pending is not None else getattr(response,"body",None))
            if pending is not None:
                # The dispatcher/owned lease has returned; only HTTP delivery
                # remains. Let aiohttp finalize EOF after middleware returns.
                from .stage_deadline import stage_deadline
                del response["bridge_pending_sse"]
                trace["bridge_delivery_state"]="writing"
                try:
                    async with stage_deadline("stream_write",10):
                        await response.write(pending)
                except (ConnectionResetError,BrokenPipeError,asyncio.CancelledError):
                    trace["bridge_delivery_state"]="interrupted"
                    audit_event("delivery",outcome="interrupted")
                    raise
                except Exception:
                    trace["bridge_delivery_state"]="failed"
                    audit_event("delivery",outcome="failed")
                    raise
                trace["bridge_delivery_state"]="error_written" if response.get("send_failed",False) else "written"
                if not response.get("send_failed",False) and not response.get("bridge_responses_sse"):
                    trace["bridge_sse_done_written"]=True
                audit_event("delivery",outcome=trace["bridge_delivery_state"])
            status = "stream_error" if response.get("send_failed", False) else str(response.status)
            if not response.prepared:
                response.headers["X-Request-ID"] = trace["id"]
            if trace.get("sse_done_wall_ns") and not response.get("send_failed",False) and response.status < 400:
                # Complete the actual aiohttp write before recording delivery.
                # write_eof is idempotent for a stream already finalized.
                try:
                    if not response.prepared:
                        await response.prepare(request)
                    await response.write_eof()
                except BaseException as exc:
                    audit_event("client_delivery_failed",reason=type(exc).__name__,
                                network_request_id=trace.get("sse_network_request_id"))
                    raise
                delivered_ns=trace.get("client_delivery_wall_ns") or time.time_ns()
                delivered_mono=trace.get("client_delivery_monotonic") or time.monotonic()
                audit_event("client_delivery",network_request_id=trace.get("sse_network_request_id"),
                            sse_done_wall_ns=trace["sse_done_wall_ns"],client_delivery_wall_ns=delivered_ns,
                            sse_to_delivery_ms=round((delivered_mono-trace["sse_done_monotonic"])*1000,3),
                            delivery_boundary="server_write_eof")
            return response
        except web.HTTPException as exc:
            response=exc
            status=str(exc.status)
            exc.headers["X-Request-ID"]=trace["id"]
            raise
        except asyncio.CancelledError:
            status = "cancelled"
            raise
        finally:
            mark("finished")
            live_log(request_id,"result",status=status,http_status=response.status if response is not None else None)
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
                "foreground_hold_ms":("foreground_wait_end","foreground_released"),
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
                "client_first_content_ms":("received","client_first_content"),
                "generation_observed_ms":("first_content","last_content"),
                "completion_observed_ms":("submitted","finished"),
                "observer_wait_ms":("observer_start","first_content"),
                "observer_total_ms":("observer_start","observer_end"),
                "post_ack_ms":("acknowledged","first_content"),
                "finalization_ms":("last_content","finished"),
            }
            sample = {k:round((stamps[b]-stamps[a])*1000,3) for k,(a,b) in pairs.items() if a in stamps and b in stamps}
            sample.update({name: round(ms, 3) for name, ms in trace.get("phase_ms", {}).items()})
            sample.update(trace.get("labels",{}))
            sample["api_route"]=route
            sample["body_shape_observed"]="request_shape" in trace
            if "request_shape" in trace:
                sample["request_shape"]=trace["request_shape"]
            sample.update(_audit_response(response))
            sample.update(trace.get("bridge_stream_error",{}))
            for key in ("json_bridge","bridge_ignored_parameters","bridge_ignored_message_fields","bridge_invalid_first_response","bridge_repair_attempted","bridge_repair_succeeded","bridge_prefix_repair_attempted","bridge_prefix_repair_succeeded",
                        "bridge_validation","bridge_attempts","bridge_finish_reason","bridge_tool_call_count","bridge_response_chars","bridge_live_content_chars","bridge_live_content_frames","stream_guard_attempts","bridge_delivery_state","bridge_sse_done_written","bridge_json_warning_count","bridge_repair_guard_reason","bridge_empty_terminal_recovered","bridge_initial_reply_shape","bridge_repair_reply_shape","bridge_initial_failure_reason","bridge_failure_reason"):
                if key in trace:sample[key]=trace[key]
            sample["http_status"]=response.status if response is not None else trace.get("bridge_stream_http_status")
            sample["submission_state"]=("acknowledged" if "acknowledged" in stamps else "submitted" if "submitted" in stamps
                                        else "not_submitted" if trace.get("ui_rate_limit_no_send")
                                        else "uncertain" if "send_start" in stamps else "not_submitted")
            sample.update(request_id=trace["id"], cdp_calls=trace["cdp_calls"], status=status,
                          cdp_methods=dict(trace["methods"]),cdp_error_count=trace.get("cdp_error_count",0),
                          cdp_errors=trace.get("cdp_errors",[]))
            sample["cdp_timings"] = {
                method: {key: round(value, 3) if isinstance(value, float) else value
                         for key, value in row.items()}
                for method, row in trace.get("cdp_timings", {}).items()
            }
            self.samples.append(sample)
            self.status[status] += 1
            self.inflight -= 1
            active_trace.reset(token)
            logger.info("Kestrel request id=%s timings=%s",trace["id"],sample)
            result_keys=("http_status","total_ms","submission_state","cdp_calls","body_shape_observed","json_bridge",
                         "bridge_validation","bridge_ignored_parameters","bridge_ignored_message_fields","bridge_attempts","bridge_finish_reason",
                         "bridge_tool_call_count","bridge_response_chars","bridge_live_content_chars","bridge_live_content_frames","stream_guard_attempts","bridge_delivery_state","bridge_sse_done_written","bridge_json_warning_count","bridge_repair_guard_reason","bridge_empty_terminal_recovered","bridge_initial_reply_shape","bridge_repair_reply_shape","bridge_initial_failure_reason","bridge_failure_reason",
                         "bridge_repair_attempted","bridge_repair_succeeded","bridge_prefix_repair_attempted","bridge_prefix_repair_succeeded","error_code","error_param","error_type","timeout_stage")
            logger.info("API result id=%s status=%s details=%s",trace["id"],status,
                        json.dumps({k:sample[k] for k in result_keys if k in sample},ensure_ascii=True,separators=(",",":")))

    async def headers(self, request, response):
        trace = active_trace.get()
        if trace is not None:
            response.headers["X-Request-ID"] = trace["id"]

    async def metrics(self, request):
        if (error := self.check_auth(request)) is not None:
            return error
        successful = [s for s in self.samples if s["status"] == "200"]
        summary = {}
        for k in ("total_ms","queue_ms","dispatcher_wait_ms","post_pool_queue_ms","mutation_lock_ms","recovery_ms","navigation_ms","validation_ms","submit_ms","request_to_send_ms","pool_acquire_ms","foreground_wait_ms","foreground_activation_ms","foreground_probe_ms","foreground_switch_ms","foreground_focus_ms","foreground_verify_ms","send_ready_ms","send_dispatch_ms","baseline_ms","listener_check_ms","anchor_ms","composer_input_ms","guard_ms","send_click_ms","send_to_first_content_ms","ack_ms","ttft_ms","client_first_content_ms","generation_observed_ms","completion_observed_ms","finalization_ms","observer_wait_ms","observer_total_ms","post_ack_ms","cdp_calls"):
            values = sorted(s[k] for s in successful if k in s)
            if values:
                summary[k] = {"n":len(values),"p50":values[math.ceil(.5*len(values))-1],"p95":values[math.ceil(.95*len(values))-1],"p99":values[math.ceil(.99*len(values))-1]}
        for key in ("foreground_hold_ms", "model_effort_ms", "model_family_menu_ms",
                    "model_selection_read_ms", "model_menu_close_ms", "model_control_wait_ms",
                    "privacy_validation_ms","fresh_view_probe_ms","draft_recovery_ms",
                    "identity_wait_ms","dom_ack_wait_ms","anchor_ack_probe_ms",
                    "send_dom_roundtrip_ms","send_dom_js_ms","send_dom_check_ms","send_dom_click_ms",
                    "send_dom_outside_js_ms","send_dom_before_js_ms","send_dom_after_js_ms"):
            values = sorted(s[key] for s in successful if key in s)
            if values:
                summary[key] = {"n":len(values),"p50":values[math.ceil(.5*len(values))-1],
                                "p95":values[math.ceil(.95*len(values))-1],"p99":values[math.ceil(.99*len(values))-1]}
        methods = Counter()
        for sample in successful:
            methods.update(sample.get("cdp_methods", {}))
        method_timings = {}
        for sample in self.samples:
            for method, row in sample.get("cdp_timings", {}).items():
                agg = method_timings.setdefault(method, {})
                for key, value in row.items():
                    if key == "max_total_ms":
                        agg[key] = max(agg.get(key, 0), value)
                    else:
                        agg[key] = agg.get(key, 0) + value
        for row in method_timings.values():
            for key, value in tuple(row.items()):
                if isinstance(value, float):
                    row[key] = round(value, 3)
            row["mean_total_ms"] = round(row["total_ms"] / row["attempts"], 3)
        dispatcher = self.dispatcher_status() if self.dispatcher_status else None
        # Authenticated and bounded; only timings, opaque request IDs and
        # fixed diagnostic categories. No prompts, URLs or browser payloads.
        recent_fields = ("request_id","status","total_ms","client_first_content_ms","navigation_ms","validation_ms",
                         "request_to_send_ms","send_to_first_content_ms","finalization_ms",
                         "foreground_activation_ms","foreground_wait_ms","composer_input_ms",
                         "submit_ms","cdp_calls","pool_acquire_ms","send_ready_ms","send_dispatch_ms",
                         "send_click_ms","ack_ms","ack_source","identity_wait_ms","dom_ack_wait_ms",
                         "anchor_ack_probe_ms","fresh_view_path","fresh_view_probe_ms","draft_recovery_ms",
                         "send_dom_roundtrip_ms","send_dom_js_ms","send_dom_check_ms","send_dom_click_ms",
                         "send_dom_outside_js_ms","send_dom_before_js_ms","send_dom_after_js_ms",
                         "cdp_error_count","cdp_errors","timeout_stage","api_route","body_shape_observed",
                         "request_shape","error_code","error_param","error_type","json_bridge",
                         "bridge_ignored_parameters","bridge_ignored_message_fields","bridge_invalid_first_response","bridge_repair_attempted","bridge_repair_succeeded","bridge_prefix_repair_attempted","bridge_prefix_repair_succeeded",
                         "http_status","submission_state","bridge_validation","bridge_attempts","bridge_finish_reason",
                         "bridge_tool_call_count","bridge_response_chars","bridge_live_content_chars","bridge_live_content_frames","stream_guard_attempts","bridge_delivery_state","bridge_sse_done_written","bridge_json_warning_count","bridge_repair_guard_reason","bridge_empty_terminal_recovered","bridge_initial_reply_shape","bridge_repair_reply_shape","bridge_initial_failure_reason","bridge_failure_reason")
        recent = [{k: sample[k] for k in recent_fields if k in sample}
                  for sample in list(self.samples)[-32:]]
        from .json_bridge import enabled
        return web.json_response({"version":"kestrel-"+__version__,"runtime_update":15,"runtime_revision":"15.2.6","json_bridge_enabled":enabled(),"recent_requests":recent,"cdp_methods_window":dict(methods),"cdp_method_timings_window":method_timings,"inflight":self.inflight,"limit":self.limit,"browser_workers_per_process":self.browser_workers,"execution_mode":self.execution_mode,**({"dispatcher":dispatcher} if dispatcher else {}),"queue_timeout_seconds":self.queue_seconds,"timeout_stages":dict(Counter(s["timeout_stage"] for s in self.samples if "timeout_stage" in s)),"rejected":self.rejected,"statuses":dict(self.status),"window":len(self.samples),"success_latency":summary})
