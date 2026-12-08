"""Per-send timing diagnostics; no payload text, hashes or credentials."""
import json
import logging
import math
import os
import time

logger = logging.getLogger(__name__)


def number(value):
    return value if type(value) in (int, float) and math.isfinite(value) else None


class SendTrace:
    def __init__(self, request_id, sequence):
        self.enabled = os.getenv("KESTREL_SEND_TRACE", "1") == "1"
        self.request_id = request_id
        self.sequence = sequence
        self.origin = time.monotonic()
        self.stamps = {}
        self.fields = {}
        self.closed = False

    def mark(self, name):
        if self.enabled:
            self.stamps.setdefault(name, time.monotonic())

    def update(self, **fields):
        if self.enabled:
            self.fields.update(fields)

    def mismatch(self, expected, actual, first):
        if not self.enabled:
            return
        tail = 0
        limit = min(len(expected), len(actual)) - first
        while tail < limit and expected[-tail-1] == actual[-tail-1]:
            tail += 1
        e = expected[first:len(expected)-tail if tail else len(expected)]
        a = actual[first:len(actual)-tail if tail else len(actual)]
        self.update(expected_chars=len(expected), actual_chars=len(actual),
                    first_difference=first, common_suffix_chars=tail,
                    expected_changed_chars=len(e), actual_changed_chars=len(a),
                    whitespace_only_change=not e.strip() and not a.strip(),
                    expected_newlines=expected.count("\n"),actual_newlines=actual.count("\n"),
                    expected_backslashes=expected.count(chr(92)),actual_backslashes=actual.count(chr(92)))
        # Diagnostic only: compare canonical JSON, never accept a mismatch
        # on this basis. No values, keys, or digests leave this scope.
        if max(len(expected),len(actual))<=2*1024*1024:
            started=time.monotonic()
            from .json_bridge import strict_loads
            parsed=[]
            for text in (expected,actual):
                try:
                    parsed.append(json.dumps(strict_loads(text),ensure_ascii=True,sort_keys=True,
                                             separators=(",",":"),allow_nan=False))
                except (ValueError,TypeError,RecursionError):
                    parsed.append(None)
            self.update(expected_json_valid=parsed[0] is not None,actual_json_valid=parsed[1] is not None,
                        canonical_json_match=(parsed[0]==parsed[1] if all(v is not None for v in parsed) else None),
                        canonical_compare_ms=round((time.monotonic()-started)*1000,3))

    def helper(self, value):
        if not self.enabled or not isinstance(value, dict):
            return
        timings = value.get("sendTrace")
        if not isinstance(timings, dict):
            return
        for key in ("browser_start_wall_ms","first_input_ms","last_input_ms",
                    "input_events","send_click_ms","send_click_wall_ms","browser_elapsed_ms",
                    "first_button_click_ms","click_events","enter_ms","first_mutation_ms","last_mutation_ms",
                    "mutation_events","initial_editor_chars","click_editor_chars","max_timer_lag_ms"):
            v = number(timings.get(key))
            if v is not None and 0 <= v <= 10**14:
                self.fields[key] = round(v,3)
        for key in ("initial_editor_matches","click_editor_matches"):
            if type(timings.get(key)) is bool:
                self.fields[key]=timings[key]
        allowed={"initializing","finding_editor","checking_draft","inserting","verifying",
                 "waiting_for_send","sending","confirming","completed"}
        changes=timings.get("stage_changes")
        if isinstance(changes,list):
            self.fields["stage_changes"]=[{"stage":v["stage"],"ms":round(v["ms"],3)}
                for v in changes[:24] if isinstance(v,dict) and isinstance(v.get("stage"),str)
                and v["stage"] in allowed and number(v.get("ms")) is not None and 0<=v["ms"]<=10**8]

    def emit(self, phase):
        if not self.enabled:
            return
        stamps = self.stamps
        pairs = {
            "submit_total_ms":("send_start","identity_resumed"),
            "capture_scope_setup_ms":("editor_ready","scope_armed"),
            "guard_ms":("scope_armed","guard_end"),
            "guard_to_dispatch_ms":("guard_end","helper_dispatch"),
            "dispatch_to_post_ms":("helper_dispatch","post_seen"),
            "post_to_parse_start_ms":("post_seen","parse_start"),
            "postdata_fetch_ms":("postdata_fetch_start","postdata_fetch_end"),
            "json_parse_ms":("json_parse_start","json_parse_end"),
            "hash_compare_ms":("hash_start","hash_end"),
            "post_processing_ms":("parse_start","parse_end"),
            "post_to_http_headers_ms":("post_seen","http_headers"),
            "parse_to_identity_ms":("parse_end","identity_resolved"),
            "dispatch_to_identity_ms":("helper_dispatch","identity_resolved"),
            "identity_resume_ms":("identity_resolved","identity_resumed"),
            "headers_to_sse_dispatch_ms":("http_headers","sse_open_start"),
            "sse_open_roundtrip_ms":("sse_open_start","sse_open_end"),
            "headers_to_sse_open_ms":("http_headers","sse_open_end"),
            "headers_to_first_cdp_data_ms":("http_headers","first_cdp_data"),
            "dispatch_to_helper_return_ms":("helper_dispatch","helper_return"),
        }
        durations = {k:round((stamps[b]-stamps[a])*1000,3) for k,(a,b) in pairs.items()
                     if a in stamps and b in stamps and stamps[b]>=stamps[a]}
        data = {**self.fields, **durations}
        click = data.get("send_click_wall_ms")
        post = data.get("post_browser_wall_ms")
        if click is not None and post is not None and post >= click:
            data["browser_click_to_post_ms"] = round(post-click,3)
        start=data.get("browser_start_wall_ms")
        if start is not None and post is not None and post>=start:
            data["browser_start_to_post_ms"]=round(post-start,3)
        for key,a,b,scale in (
            ("browser_post_to_headers_ms","post_cdp_timestamp","headers_cdp_timestamp",1000),
            ("cdp_upload_ms","cdp_sendStart","cdp_sendEnd",1),
            ("cdp_server_and_network_wait_ms","cdp_sendEnd","cdp_receiveHeadersStart",1),
            ("cdp_headers_receive_ms","cdp_receiveHeadersStart","cdp_receiveHeadersEnd",1),
        ):
            left,right=data.get(a),data.get(b)
            if left is not None and right is not None and right>=left:
                data[key]=round((right-left)*scale,3)
        if "browser_post_to_headers_ms" in data and "post_to_http_headers_ms" in data:
            data["cdp_event_delivery_gap_delta_ms"]=round(data["post_to_http_headers_ms"]-data["browser_post_to_headers_ms"],3)
        logger.info("SEND_TRACE request_id=%s seq=%s phase=%s %s",
                    self.request_id or "warmup", self.sequence, phase,
                    json.dumps(data,separators=(",",":"),allow_nan=False))

    def close(self):
        if self.closed:
            return
        self.closed = True
        self.emit("final")
