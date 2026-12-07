"""Bounded, process-local matching of verified Chat Completions history."""
from collections import OrderedDict
import hashlib
import hmac
import json
import secrets
import time

from .json_bridge import normalize_messages


class ConversationHistory:
    def __init__(self, *, capacity=1024, lifetime=3600, clock=time.monotonic):
        self.capacity = capacity
        self.lifetime = lifetime
        self.clock = clock
        self.secret = secrets.token_bytes(32)
        self.entries = OrderedDict()

    def key(self, scope, messages):
        normalized, _ = normalize_messages(messages)
        for message in normalized:
            if message["role"] == "assistant":
                for field in ("refusal", "tool_calls"):
                    if message.get(field) in (None, []):
                        message.pop(field, None)
        payload = json.dumps([scope, normalized], ensure_ascii=True,
                             sort_keys=True, separators=(",", ":"), allow_nan=False)
        return hmac.digest(self.secret, payload.encode(), hashlib.sha256)

    def match(self, scope, messages):
        # A new suffix must contain only inputs. Branches or edits to any
        # earlier turn cannot match the verified end of a conversation.
        end = len(messages)
        while end and messages[end - 1]["role"] in ("user", "tool", "function"):
            end -= 1
        if not 0 < end < len(messages) or messages[end - 1]["role"] != "assistant":
            return None
        tool_ids = {call["id"] for call in messages[end - 1].get("tool_calls") or []}
        results = [message.get("tool_call_id") for message in messages[end:]
                   if message["role"] == "tool"]
        if results and (len(results) != len(set(results)) or set(results) != tool_ids):
            return None
        key = self.key(scope, messages[:end])
        cid, expires = self.entries.get(key, (None, 0))
        return (cid, end) if cid and expires > self.clock() else None

    def forget(self, cid):
        for key in [key for key, (saved, _) in self.entries.items() if saved == cid]:
            del self.entries[key]

    def remember(self, scope, messages, reply, cid):
        key = self.key(scope, [*messages, reply])
        previous, expires = self.entries.get(key, (cid, 0))
        now = self.clock()
        # Identical histories in different browser conversations are ambiguous.
        self.entries[key] = (cid if expires <= now or previous == cid else None,
                             now + self.lifetime)
        self.entries.move_to_end(key)
        while len(self.entries) > self.capacity:
            self.entries.popitem(last=False)
