"""Input integrity classification for browser-submitted protocol JSON.

Default audit mode preserves compatibility while measuring actual mutations.
Strict mode rejects changed protocol payloads rather than guessing how to
repair user messages. Never rewrite a caller's messages or resubmit them.
"""
import json
import os

from .json_bridge import MAX_JSON, MARKDOWN_PUNCTUATION, strict_loads

PROTOCOLS = frozenset(("kestrel-json-v1", "kestrel-text-v1"))


def mode():
    value=os.getenv("KESTREL_INPUT_GUARD","audit").lower()
    return value if value in ("audit","strict","off") else "audit"


def escape_diagnostics(expected, actual):
    """Describe the first changed boundary without exposing prompt text."""
    if not isinstance(expected,str) or not isinstance(actual,str):
        return {}
    if max(len(expected),len(actual))>MAX_JSON or expected==actual:
        return {}
    first=next((i for i,(left,right) in enumerate(zip(expected,actual))
                if left!=right),min(len(expected),len(actual)))
    # The common observed case is a new backslash inserted before an
    # escaped quote. Do not infer the transformation beyond this boundary.
    slash=chr(92)
    start=first-1 if first and expected[first-1]==slash else first
    kind="other"
    if expected[start:start+2]==slash+'"':kind="escaped_quote"
    elif expected[start:start+2]==slash*2:kind="escaped_backslash"
    elif expected[start:start+2]==slash+"u":kind="unicode_escape"
    elif expected[start:start+1]==slash:kind="other_escape"
    added=(actual[first:first+1]==slash and
           actual[first+1:first+9]==expected[first:first+8])
    return {"input_guard_first_difference":first,"input_guard_boundary_kind":kind,
            "input_guard_backslash_inserted":added}


def serializer_diagnostics(expected,actual):
    """Classify a bounded, exact insertion-only transformation; no raw values.

    A successful scan proves that removing only extra backslashes recovers
    the exact original string. This is diagnostic only, never a repair.
    """
    if not isinstance(expected,str) or not isinstance(actual,str):return {}
    if max(len(expected),len(actual))>MAX_JSON or expected==actual:return {}
    if len(actual)<=len(expected):
        return {"input_guard_serializer_pattern":"other"}
    i=j=0
    counts={"quote":0,"backslash":0,"markdown":0,"other":0}
    slash=chr(92)
    while i<len(expected) and j<len(actual):
        if expected[i]==actual[j]:
            i+=1;j+=1;continue
        if actual[j]==slash and j+1<len(actual) and actual[j+1]==expected[i]:
            c=expected[i]
            key="quote" if c=='"' else "backslash" if c==slash else "markdown" if c in MARKDOWN_PUNCTUATION else "other"
            counts[key]+=1;j+=1
        else:return {"input_guard_serializer_pattern":"other"}
    if i!=len(expected) or j!=len(actual):
        return {"input_guard_serializer_pattern":"other"}
    return {"input_guard_serializer_pattern":"backslash_insertions_only",
            **{"input_guard_inserted_"+k:v for k,v in counts.items()}}


def assess(expected, actual):
    """Fixed metadata only; no payload text, values, names or digests."""
    if not isinstance(expected,str) or not isinstance(actual,str):
        return {"input_guard_status":"not_applicable"}
    if max(len(expected),len(actual))>MAX_JSON:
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
        details={"input_guard_status":"invalid_json","input_guard_error_kind":kind,
                 "input_guard_error_offset":exc.pos}
        if kind=="invalid_escape":
            # Record a fixed category only, never the character or nearby data.
            tail=actual[exc.pos:exc.pos+2]
            char=tail[1:] if tail.startswith(chr(92)) else actual[exc.pos:exc.pos+1]
            details["input_guard_escape_class"]=(
                "markdown_punctuation" if char and char in ("!#$%&'()*+,-.:;<=>?@[]^_{|}~"+chr(96))
                else "whitespace" if char and char.isspace()
                else "letter_or_digit" if char and char.isalnum()
                else "other")
        return details
    except (ValueError,TypeError,RecursionError):
        return {"input_guard_status":"invalid_json","input_guard_error_kind":"strict_rejected"}
    try:
        same=json.dumps(original,ensure_ascii=True,sort_keys=True,separators=(",",":"),allow_nan=False)==json.dumps(received,ensure_ascii=True,sort_keys=True,separators=(",",":"),allow_nan=False)
    except (ValueError,TypeError,RecursionError):
        same=False
    return {"input_guard_status":"equivalent" if same else "changed_json"}
