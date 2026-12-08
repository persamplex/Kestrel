"""Suppress identical proposals within a single validated assistant response.

Never execute calls, infer argument equivalence beyond canonical JSON,
drop distinct arguments, or deduplicate across turns. Apply only after
full original tool choice, parallelism and schema validation.
"""
import json
import os

HINT=("Within one answer propose each identical function name and arguments only once. "
      "If a repeat is necessary, use a later turn after the first result and explain why.")


def enabled():
    return os.getenv("KESTREL_DUPLICATE_TOOL_GUARD","1")=="1"


def filter_calls(message):
    calls=message.get("tool_calls") or []
    if not enabled() or len(calls)<2:return message,0
    from .json_bridge import strict_loads
    seen=set()
    unique=[]
    for call in calls:
        f=call["function"]
        # Already validated. Canonicalize key order recursively, preserving
        # array order, JSON types, strings, and all values.
        args=strict_loads(f["arguments"])
        key=(f["name"],json.dumps(args,sort_keys=True,ensure_ascii=True,
                                 separators=(",",":"),allow_nan=False))
        if key in seen:continue
        seen.add(key)
        unique.append(call)
    removed=len(calls)-len(unique)
    return ({**message,"tool_calls":unique},removed) if removed else (message,0)
