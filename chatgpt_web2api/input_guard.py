"""Input integrity classification for browser-submitted protocol JSON.

Default audit mode preserves compatibility while measuring actual mutations.
Strict mode rejects changed protocol payloads rather than guessing how to
repair user messages. Never rewrite a caller's messages or resubmit them.
"""
import json
import os

from .json_bridge import MAX_REPLY, strict_loads

PROTOCOLS = frozenset(("kestrel-json-v1", "kestrel-text-v1"))


def mode():
    value=os.getenv("KESTREL_INPUT_GUARD","audit").lower()
    return value if value in ("audit","strict","off") else "audit"


def assess(expected, actual):
    """Fixed metadata only; no payload text, values, names or digests."""
    if not isinstance(expected,str) or not isinstance(actual,str):
        return {"input_guard_status":"not_applicable"}
    if max(len(expected),len(actual))>MAX_REPLY:
        return {"input_guard_status":"size_limit"}
    try:
        original=strict_loads(expected)
    except (ValueError,TypeError,RecursionError):
        return {"input_guard_status":"not_applicable"}
    if not isinstance(original,dict) or original.get("protocol") not in PROTOCOLS:
        return {"input_guard_status":"not_applicable"}
    try:
        received=strict_loads(actual)
    except json.JSONDecodeError as exc:
        # Fixed categories only; no exception text or raw document.
        kind=next((k for p,k in (("Invalid \\escape","invalid_escape"),
                  ("Invalid \\u","invalid_unicode"),("Extra data","extra_data"),
                  ("Expecting ',' delimiter","missing_comma_or_quote"),
                  ("Expecting value","missing_value"),
                  ("Invalid control character","literal_control"))
                  if exc.msg.startswith(p)),"other")
        return {"input_guard_status":"invalid_json","input_guard_error_kind":kind,
                "input_guard_error_offset":exc.pos}
    except (ValueError,TypeError,RecursionError):
        return {"input_guard_status":"invalid_json","input_guard_error_kind":"strict_rejected"}
    try:
        same=json.dumps(original,ensure_ascii=True,sort_keys=True,separators=(",",":"),allow_nan=False)==json.dumps(received,ensure_ascii=True,sort_keys=True,separators=(",",":"),allow_nan=False)
    except (ValueError,TypeError,RecursionError):
        same=False
    return {"input_guard_status":"equivalent" if same else "changed_json"}
