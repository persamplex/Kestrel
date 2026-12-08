"""Bounded, process-local matching of verified Chat Completions history."""
from collections import OrderedDict
import hashlib
import hmac
import json
import os
import secrets
import time

from .json_bridge import normalize_messages


class ContextPrism:
    """Exact, scoped fingerprints for optional repeated catalog compaction."""
    MAX_REUSES = 2
    # One extra reuse only at a verified tool-result boundary. The following
    # turn must refresh, even if it is another tool result.
    MAX_POST_TOOL_REUSES = MAX_REUSES + 1

    @staticmethod
    def catalog(body):
        tools = body.get("tools") or []
        if not tools or body.get("tool_choice") == "none":
            return None
        payload = json.dumps([body.get("model"), tools], sort_keys=True,
                             ensure_ascii=True, separators=(",", ":"), allow_nan=False)
        return hashlib.sha256(payload.encode()).hexdigest()


class ConversationHistory:
    def __init__(self, *, capacity=1024, lifetime=3600, clock=time.monotonic):
        self.capacity = capacity
        self.lifetime = lifetime
        self.clock = clock
        self.secret = secrets.token_bytes(32)
        self.entries = OrderedDict()
        self.catalogs = {}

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

    def catalog_reference(self, scope, messages, match, body):
        if not match or self.match(scope, messages) != match:
            return None
        key = self.key(scope, messages[:match[1]])
        saved = self.catalogs.get(key)
        digest = ContextPrism.catalog(body)
        if not digest or not saved or saved[0] != digest:
            return None
        # match() already binds all tool IDs to the exact scoped prior reply.
        # Only a complete tool-only suffix can defer a scheduled refresh.
        suffix = messages[match[1]:]
        post_tool = (os.getenv("KESTREL_POST_TOOL_GUARD","1")=="1"
                     and bool(suffix) and all(m["role"]=="tool" for m in suffix))
        limit = ContextPrism.MAX_POST_TOOL_REUSES if post_tool else ContextPrism.MAX_REUSES
        if saved[1] >= limit:
            return None
        reference={"sha256": digest, "names": [t["function"]["name"] for t in body["tools"]],
                   "reuse_count": saved[1] + 1}
        if post_tool and saved[1]>=ContextPrism.MAX_REUSES:
            reference["refresh_deferred_for_tool_result"]=True
        return reference

    def forget(self, cid):
        for key in [key for key, (saved, _) in self.entries.items() if saved == cid]:
            del self.entries[key]
            self.catalogs.pop(key, None)

    def remember(self, scope, messages, reply, cid, *, body=None, catalog_reuses=0):
        key = self.key(scope, [*messages, reply])
        previous, expires = self.entries.get(key, (cid, 0))
        now = self.clock()
        # Identical histories in different browser conversations are ambiguous.
        self.entries[key] = (cid if expires <= now or previous == cid else None,
                             now + self.lifetime)
        self.catalogs.pop(key, None)
        if self.entries[key][0] and body is not None:
            digest = ContextPrism.catalog(body)
            if digest:
                self.catalogs[key] = (digest, catalog_reuses)
        self.entries.move_to_end(key)
        while len(self.entries) > self.capacity:
            old_key, _ = self.entries.popitem(last=False)
            self.catalogs.pop(old_key, None)


class PendingToolChats:
    """Keep the original browser conversation reserved while tool outputs are outstanding."""
    def __init__(self, *, lifetime=21600, clock=time.monotonic):
        self.lifetime=lifetime
        self.clock=clock
        self.pending={}

    def protected(self):
        now=self.clock()
        for cid, (_, expires) in list(self.pending.items()):
            if expires<=now:
                del self.pending[cid]
        return {"conversation:"+cid for cid in self.pending}

    def update(self, cid, messages, reply):
        self.protected()
        waiting=set(self.pending.get(cid,(set(),0))[0])
        # Only the newest input suffix can resolve an outstanding call.
        # Historical tool results in a replay cannot release a newer pin.
        for message in reversed(messages):
            if message.get("role")=="assistant":
                break
            if message.get("role")=="tool":
                waiting.discard(message.get("tool_call_id"))
        for call in reply.get("tool_calls") or []:
            if isinstance(call.get("id"),str):
                waiting.add(call["id"])
        if waiting:
            self.pending[cid]=(waiting,self.clock()+self.lifetime if self.lifetime>0 else float("inf"))
        else:
            self.pending.pop(cid,None)
