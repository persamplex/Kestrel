"""Read the response to an already submitted, scoped browser request."""
from __future__ import annotations

import asyncio
import base64
import codecs
import json
import re
import time
from dataclasses import dataclass

ID = re.compile(r"^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$", re.I)
MAX_BYTES = 16 * 1024 * 1024


class NetworkReplyError(Exception):
    def __init__(self, reason, network_request_id=None, conversation_id=None):
        self.reason=reason
        self.network_request_id=network_request_id
        self.conversation_id=conversation_id
        super().__init__("Network response failed: "+reason)


@dataclass(frozen=True)
class RawUpdate:
    """A provisional public snapshot change, not a client-facing delta."""
    text: str
    replace: bool = False


class NetworkReply:
    def __init__(self, conversation_id=None):
        self.expected_conversation = conversation_id
        self.conversation_id = None
        self.input_id = None
        self.current = None
        self.messages = {}
        self.previous_op = None
        self.previous_path = None
        self.decoder = codecs.getincrementaldecoder("utf-8")("strict")
        self.tail = ""
        self.data = []
        self.bytes = 0
        self.done = False
        self.failed = None
        self.changed = asyncio.Event()
        self.started = False
        self.opening = False
        self.pending = []
        self.pending_bytes = 0
        self.last_activity = time.monotonic()
        self.first_event_at = None
        self.done_at = None
        self.done_wall_ns = None
        self.loading_finished = False

    def fail(self, reason):
        if not self.done:
            self.failed = reason
            self.changed.set()

    def _conversation(self, cid):
        if cid is None:
            return
        if not isinstance(cid, str) or not ID.fullmatch(cid):
            raise ValueError("invalid conversation identity")
        if (self.expected_conversation and cid != self.expected_conversation) or (self.conversation_id and cid != self.conversation_id):
            raise ValueError("conversation identity changed")
        self.conversation_id = cid

    def feed_b64(self, value):
        if not value or self.failed or self.done:
            return
        try:
            self.feed(base64.b64decode(value, validate=True))
        except (ValueError, TypeError):
            self.fail("invalid_stream_encoding")

    def feed(self, raw):
        if self.failed or self.done:
            return
        self.bytes += len(raw)
        if self.bytes > MAX_BYTES:
            self.fail("stream_size_limit")
            return
        self.last_activity = time.monotonic()
        try:
            self.tail += self.decoder.decode(raw)
            while "\n" in self.tail:
                line, self.tail = self.tail.split("\n", 1)
                line = line.rstrip("\r")
                if not line:
                    if self.data:
                        self.event("\n".join(self.data))
                        self.data.clear()
                elif line.startswith("data:"):
                    self.data.append(line[5:].lstrip(" "))
        except (ValueError, TypeError, KeyError, IndexError, UnicodeError):
            self.fail("unsupported_or_invalid_sse")
        self.changed.set()

    def _patch(self, obj, inherited=False):
        if not isinstance(obj, dict):
            raise ValueError("invalid patch")
        op = obj.get("o", self.previous_op if inherited else None)
        path = obj.get("p", self.previous_path if inherited else None)
        v = obj.get("v")
        if inherited:
            self.previous_op, self.previous_path = op, path
        if op == "patch":
            if not isinstance(v, list):
                raise ValueError("invalid patch list")
            for x in v:
                self._patch(x)
            return
        if path == "" and op in ("add", "replace"):
            if not isinstance(v, dict):
                raise ValueError("invalid root snapshot")
            self._conversation(v.get("conversation_id"))
            if v.get("error") or v.get("error_code"):
                raise ValueError("upstream error")
            msg = v.get("message")
            if not isinstance(msg, dict) or not isinstance(msg.get("id"), str):
                raise ValueError("missing message")
            self.current = msg
            self.messages[msg["id"]] = msg
            return
        if not isinstance(path, str) or not path.startswith("/message/"):
            return
        if self.current is None:
            raise ValueError("patch without message")
        # Only public message content and completion flags are needed. Do not
        # retain patches to private metadata or reasoning/tool internals.
        if not any(path == p or path.startswith(p + "/") for p in ("/message/content", "/message/status", "/message/end_turn", "/message/channel", "/message/recipient")):
            return
        keys = [x.replace("~1","/").replace("~0","~") for x in path.split("/")[2:]]
        parent = self.current
        for key in keys[:-1]:
            parent = parent[int(key)] if isinstance(parent, list) else parent[key]
        key = keys[-1]
        if isinstance(parent, list):
            key = len(parent) if key == "-" else int(key)
        if op == "append":
            old = parent[key]
            if isinstance(old, str) and isinstance(v, str):
                parent[key] = old + v
            elif isinstance(old, list) and isinstance(v, list):
                old.extend(v)
            elif isinstance(old, dict) and isinstance(v, dict):
                old.update(v)
            else:
                raise ValueError("unsupported append")
        elif op == "replace":
            parent[key] = v
        elif op == "add":
            if isinstance(parent, list):
                parent.insert(key, v)
            else:
                parent[key] = v
        elif op == "remove":
            del parent[key]
        else:
            raise ValueError("unsupported operation")

    def event(self, data):
        if self.failed or self.done:
            return
        if self.first_event_at is None:
            self.first_event_at=time.monotonic()
        if data == "[DONE]":
            self.done_at=time.monotonic()
            self.done_wall_ns=time.time_ns()
            self.done = True
            self.changed.set()
            return
        obj = json.loads(data)
        if not isinstance(obj, dict):
            return
        self._conversation(obj.get("conversation_id"))
        if obj.get("error") or obj.get("error_code") or obj.get("type") == "error":
            raise ValueError("upstream error")
        if obj.get("type") == "input_message":
            inp = obj.get("input_message")
            if isinstance(inp, dict) and isinstance(inp.get("id"), str):
                incoming=inp["id"]
                if self.input_id is not None and incoming != self.input_id:
                    raise ValueError("input identity changed")
                self.input_id = incoming
        if "v" in obj and ("p" in obj or "o" in obj or self.previous_op):
            self._patch(obj, inherited=True)
        elif isinstance(obj.get("message"), dict):
            self._patch({"p":"","o":"add","v":obj})

    def result(self, captured_id):
        if not self.done or self.failed or not self.conversation_id or not captured_id:
            return None
        if self.input_id is not None and self.input_id != captured_id:
            return None
        candidates = []
        for m in self.messages.values():
            if (m.get("author") or {}).get("role") != "assistant" or m.get("channel") not in (None,"final") or m.get("recipient") != "all":
                continue
            if m.get("status") != "finished_successfully" or m.get("end_turn") is not True:
                continue
            c = m.get("content") or {}
            parts = c.get("parts")
            if c.get("content_type") != "text" or not isinstance(parts,list) or not all(isinstance(x,str) for x in parts):
                continue
            text = "\n".join(parts)
            if text.strip():
                candidates.append(text)
        if len(candidates) != 1:
            return None
        return self.conversation_id, candidates[0]

    def _live_candidate(self, captured_id):
        # Live data may come only from the public final answer, never from
        # analysis/commentary/tool channels or an ambiguous assistant identity.
        if not self.conversation_id or not captured_id or (self.input_id is not None and self.input_id != captured_id):
            return None
        candidates = []
        for m in self.messages.values():
            if ((m.get("author") or {}).get("role") != "assistant"
                    or m.get("channel") != "final" or m.get("recipient") != "all"):
                continue
            c = m.get("content") or {}
            parts = c.get("parts")
            if c.get("content_type") == "text" and isinstance(parts,list) and all(isinstance(x,str) for x in parts):
                candidates.append((m["id"], "\n".join(parts)))
        return candidates[0] if len(candidates) == 1 else None

    async def updates(self, captured_id, timeout, idle=30, *, live=False, revisions=False):
        """Yield provisional public text; revision-aware callers reconcile content.

        A raw JSON rewrite is not a change to delivered content. Keep receiving
        the original SSE in revisions mode; the caller checks the decoded
        content against its actual client-visible prefix, including at DONE.
        Legacy raw-delta callers retain append-only semantics.
        """
        deadline = time.monotonic()+timeout
        start = time.monotonic()
        first_stream_deadline=start+idle
        emitted = ""
        message_id = None
        rebase_pending = False
        while not self.failed:
            if self.done:
                break
            if live:
                candidate = self._live_candidate(captured_id)
                changed = message_id is not None and (
                    not candidate or candidate[0] != message_id or not candidate[1].startswith(emitted))
                if changed:
                    if not revisions:
                        self.failed = "live_answer_changed"
                        break
                    rebase_pending = True
                # A missing/ambiguous public candidate is not a terminal
                # error. Suppress provisional output until a unique candidate
                # returns. The verified terminal result is still mandatory.
                if candidate and (rebase_pending or len(candidate[1]) > len(emitted)):
                    message_id = candidate[0]
                    delta = candidate[1] if rebase_pending else candidate[1][len(emitted):]
                    emitted = candidate[1]
                    replacement = rebase_pending
                    rebase_pending = False
                    yield RawUpdate(delta, replacement) if revisions else delta
                    # Re-evaluate on resumption: producer may have received
                    # more SSE events while the client was applying backpressure.
                    continue
            now=time.monotonic()
            remaining=min(deadline-now, (self.last_activity+idle-now) if self.started else (first_stream_deadline-now))
            if remaining <= 0:
                self.fail("stream_timeout" if self.started else "stream_not_started")
                break
            self.changed.clear()
            try:
                await asyncio.wait_for(self.changed.wait(),remaining)
            except TimeoutError:
                self.fail("stream_timeout" if self.started else "stream_not_started")
                break
        result=self.result(captured_id)
        if result is None and not self.failed:
            self.failed=("missing_conversation_id" if not self.conversation_id else
                         "input_identity_mismatch" if self.input_id and self.input_id!=captured_id else
                         "terminal_assistant_unverified")
        if emitted and result and not revisions:
            candidate = self._live_candidate(captured_id)
            if not candidate or candidate[0] != message_id or not result[1].startswith(emitted):
                self.failed = "live_answer_changed"

    async def wait(self, captured_id, timeout, idle=30):
        async for _ in self.updates(captured_id, timeout, idle):
            pass
        return self.result(captured_id)
