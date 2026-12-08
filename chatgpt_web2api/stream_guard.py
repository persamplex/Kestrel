"""Conservative, bounded syntax repair for completed JSON bridge replies.

No model calls, no completion of truncated JSON, no inferred values, and no
weakening of the original bridge's semantic validation.
"""
import json
import os
import time
from collections import Counter

from . import json_bridge as bridge
from .kestrel import active_trace, audit_event

MAX_EDITS = 64
_WHITESPACE = " \t\r\n"
_CONTROL = {"\r": r"\r", "\n": r"\n", "\t": r"\t"}


def normalize_syntax(text):
    """Only remove trailing separators and escape literal CR/LF/TAB in strings.

    Strings, escaped quotes, and nested objects are scanned without interpreting
    or changing their values. Strict parsing afterward rejects ambiguity,
    duplicate keys, missing values, truncation and nonfinite numbers.
    """
    if not isinstance(text, str) or len(text) > bridge.MAX_REPLY:
        raise ValueError("size limit")
    out = []
    changes = Counter()
    quoted = escaped = False
    previous = ""
    depth = 0
    for i, c in enumerate(text):
        if quoted:
            if escaped:
                out.append(c)
                escaped = False
            elif c == "\\":
                out.append(c)
                escaped = True
            elif c == '"':
                out.append(c)
                quoted = False
                previous = c
            elif c in _CONTROL:
                out.append(_CONTROL[c])
                changes["literal_control"] += 1
            else:
                out.append(c)
        elif c == '"':
            out.append(c)
            quoted = True
        elif c == ",":
            # Do not turn a missing array element or value into an empty list.
            j = i + 1
            while j < len(text) and text[j] in _WHITESPACE:
                j += 1
            if (depth > 0 and previous and previous not in "{[,:" and
                    j < len(text) and text[j] in "]}"):
                changes["trailing_comma"] += 1
            else:
                out.append(c)
                previous = c
        else:
            out.append(c)
            if c in "{[":depth += 1
            elif c in "}]":depth -= 1
            if c not in _WHITESPACE:
                previous = c
        if sum(changes.values()) > MAX_EDITS:
            raise ValueError("repair budget exceeded")
    if quoted or escaped:
        raise ValueError("unterminated string")
    return "".join(out), changes


def _unwrap(raw):
    s, _ = bridge.reply_boundary(raw)
    edits=Counter()
    wrapper = bridge.FENCE.fullmatch(s)
    if wrapper is not None:
        return wrapper.group(1).strip(bridge.EXTERIOR), edits
    wrapper = bridge.ENVELOPE_TAG.fullmatch(s)
    # A single duplicated opening angle bracket was observed in real
    # responses. Only strip it when the rest is one complete, matching,
    # allowlisted wrapper. Never scan arbitrary prose or nested wrappers.
    if wrapper is None and s.startswith("<<") and not s.startswith("<<<"):
        wrapper = bridge.ENVELOPE_TAG.fullmatch(s[1:])
        if wrapper is not None:
            edits["extra_wrapper_opener"]=1
    if wrapper is not None:
        return wrapper.group("body").strip(bridge.EXTERIOR), edits
    return s, edits


# A complete, independently strict object followed ONLY by redundant
# closing delimiters is recoverable. Never drop prose, another JSON value,
# an opening delimiter, or any part of a tool argument.
_MAX_EXTRA_CLOSERS = 4


def repair_redundant_json_quote_brace_suffix(text, error):
    """Remove only the observed dangling quote+brace after a strict envelope.

    The prefix must already be a complete bridge object, not a string or
    arbitrary JSON value. Never search for an object inside prose, repair
    string-encoded arguments, or discard another complete JSON value.
    The caller still performs all semantic and emitted-prefix checks.
    """
    if (not isinstance(text,str) or len(text)>bridge.MAX_REPLY
            or not isinstance(error,json.JSONDecodeError)
            or error.doc!=text or error.msg!="Extra data"
            or text[error.pos:]!='"}'):
        raise error
    candidate=bridge.strict_loads(text[:error.pos])
    if (not isinstance(candidate,dict) or not {"content","tool_calls"}<=candidate.keys()
            or set(candidate)-{"content","tool_calls","refusal"}):
        raise error
    return candidate,Counter({"redundant_quote_brace_suffix":2})


def _load_object_with_suffix(text, *, allow_suffix=False):
    try:
        return bridge.strict_loads(text), Counter()
    except json.JSONDecodeError as exc:
        if not allow_suffix or exc.msg != "Extra data":
            raise
        if (os.getenv("KESTREL_DETERMINISTIC_JSON_BOUNDARY_REPAIR","1")=="1"
                and text[exc.pos:]=='"}'):
            return repair_redundant_json_quote_brace_suffix(text,exc)
        prefix = text[:exc.pos].rstrip(_WHITESPACE)
        suffix = text[len(prefix):]
        closers = suffix.translate(str.maketrans("", "", _WHITESPACE))
        if (len(suffix) > 32 or not 1 <= len(closers) <= _MAX_EXTRA_CLOSERS
                or any(c not in "]}" for c in closers)):
            raise
        candidate = bridge.strict_loads(prefix)
        if not isinstance(candidate, dict):
            raise
        return candidate, Counter({"extra_closing_delimiter": len(closers)})


# Only substitute existing, mismatched closing tokens in a complete
# outer-envelope suffix. Never supply missing tokens at EOF, alter quoted
# content, or choose among multiple plausible value repairs.
_MAX_BOUNDARY_SUFFIX = 32
_MAX_BOUNDARY_SUBSTITUTIONS = 2


def repair_mismatched_json_closing_boundary(text, error):
    """Repair a uniquely determined closing-token suffix, or fail closed."""
    if (not isinstance(text,str) or len(text)>bridge.MAX_REPLY
            or not isinstance(error,json.JSONDecodeError)
            or error.doc!=text or error.msg!="Expecting ',' delimiter"
            or not 0<=error.pos<len(text) or text[error.pos] not in "]}"):
        raise error
    suffix=text[error.pos:]
    if len(suffix)>_MAX_BOUNDARY_SUFFIX or any(c not in "]}"+_WHITESPACE for c in suffix):
        raise error
    # Compute the required closers from already present opening tokens.
    # Ignore all characters inside JSON strings, including escaped quotes.
    stack=[]
    quoted=escaped=False
    if not text.lstrip(_WHITESPACE).startswith("{"):
        raise error
    for i in range(error.pos):
        c=text[i]
        if quoted:
            if escaped:escaped=False
            elif c=="\\":escaped=True
            elif c=='"':quoted=False
        elif c=='"':quoted=True
        elif c in "{[":
            stack.append("}" if c=="{" else "]")
            if len(stack)>_MAX_BOUNDARY_SUFFIX:
                raise error
        elif c in "]}":
            if not stack or stack.pop()!=c:raise error
            if not stack:raise error
    if quoted or escaped or not stack:raise error
    expected=list(reversed(stack))
    actual=[c for c in suffix if c not in _WHITESPACE]
    # The number of structural tokens must already be exact. In particular,
    # do not repair a genuinely truncated reply by inventing closers.
    if len(actual)!=len(expected):raise error
    count=sum(a!=b for a,b in zip(actual,expected))
    if not 1<=count<=_MAX_BOUNDARY_SUBSTITUTIONS:raise error
    required=iter(expected)
    fixed=text[:error.pos]+"".join(c if c in _WHITESPACE else next(required) for c in suffix)
    obj=bridge.strict_loads(fixed)
    if not isinstance(obj,dict):raise error
    return obj,Counter({"mismatched_closing_delimiter":count})


def _load_with_boundary_repair(text, *, allow_suffix=False):
    try:
        return _load_object_with_suffix(text,allow_suffix=allow_suffix)
    except json.JSONDecodeError as exc:
        # Only the outer reply envelope, not a string-encoded tool argument.
        if not allow_suffix or os.getenv("KESTREL_DETERMINISTIC_JSON_BOUNDARY_REPAIR","1")!="1":
            raise
        return repair_mismatched_json_closing_boundary(text,exc)


def _strict_or_normalized(text, *, allow_suffix=False):
    try:
        return _load_with_boundary_repair(text, allow_suffix=allow_suffix)
    except json.JSONDecodeError:
        fixed, edits = normalize_syntax(text)
        if not edits:
            raise
        obj, suffix_edits = _load_with_boundary_repair(fixed, allow_suffix=allow_suffix)
        edits.update(suffix_edits)
        if sum(edits.values()) > MAX_EDITS:
            raise ValueError("repair budget exceeded")
        return obj, edits


def repair(raw, body, original, *, emitted=""):
    """Return a fully validated reply or raise the original/semantic error."""
    if (original.reason not in ("invalid_json", "function_arguments") or
            not isinstance(original.__cause__, json.JSONDecodeError) or
            not isinstance(raw, str) or len(raw) > bridge.MAX_REPLY):
        raise original
    try:
        unwrapped, wrapper_edits = _unwrap(raw)
        envelope, edits = _strict_or_normalized(unwrapped, allow_suffix=True)
        edits.update(wrapper_edits)
        if sum(edits.values()) > MAX_EDITS:
            raise original
        if not isinstance(envelope, dict):
            raise original
        calls = envelope.get("tool_calls", [])
        if isinstance(calls, list):
            for call in calls:
                fn = call.get("function") if isinstance(call, dict) else None
                if not isinstance(fn, dict) or not isinstance(fn.get("arguments"), str):
                    continue
                args, inner_edits = _strict_or_normalized(fn["arguments"])
                if inner_edits:
                    fn["arguments"] = args
                    edits.update({"arguments_" + k: v for k, v in inner_edits.items()})
                if sum(edits.values()) > MAX_EDITS:
                    raise original
        if not edits:
            raise original
        if emitted and (not isinstance(envelope.get("content"), str)
                        or not envelope["content"].startswith(emitted)):
            raise bridge.BridgeError("Live content differs from verified final reply")
        fixed = json.dumps(envelope, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
    except (ValueError, RecursionError, TypeError):
        raise original from original.__cause__
    # The same strict schema, tool choice, name, arguments, refusal and
    # structured content checks apply to repaired replies as to normal replies.
    message, finish = bridge.parse_reply(fixed, body)
    return message, finish, dict(edits)


def parse_reply(raw, body, *, emitted="", attempt="initial"):
    """Strict first, then at most one local normalization, never blind retry."""
    try:
        return bridge.parse_reply(raw, body)
    except bridge.BridgeError as original:
        if (os.getenv("KESTREL_STREAM_GUARD", "1") != "1" or
                original.reason not in ("invalid_json", "function_arguments") or
                not isinstance(original.__cause__, json.JSONDecodeError)):
            raise
        started = time.monotonic()
        trace = active_trace.get()
        report = {"attempt": attempt, "initial_reason": original.reason,
                  **bridge.parse_error_diagnostics(original)}
        try:
            message, finish, edits = repair(raw, body, original, emitted=emitted)
        except bridge.BridgeError as exc:
            report.update(outcome="rejected", reason=exc.reason)
            raise
        else:
            report.update(outcome="repaired", edits=edits)
            return message, finish
        finally:
            report["elapsed_ms"] = round((time.monotonic()-started)*1000,3)
            if trace is not None:
                trace.setdefault("stream_guard_attempts", []).append(report)
            audit_event("stream_guard", **report)
