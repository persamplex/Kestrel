"""Bounded, optionally durable matching of verified Chat Completions history."""
from collections import OrderedDict
import hashlib
import hmac
import json
import os
import secrets
import time
import logging
import math
import re
from .local_affinity_state import LocalState

logger=logging.getLogger(__name__)
CID_RE=re.compile(r"^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$",re.I)
HEX_RE=re.compile(r"^[0-9a-f]{64}$")

from .json_bridge import normalize_messages,instruction_signature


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
    def __init__(self, *, capacity=1024, lifetime=3600, clock=time.monotonic,
                 wall_clock=time.time,state_file=None):
        self.capacity = capacity
        self.lifetime = lifetime
        self.clock = clock
        self.secret = secrets.token_bytes(32)
        self.entries = OrderedDict()
        self.catalogs = {}
        # A completed browser turn with an undecodable API response still
        # advanced that conversation. Keep a separate exact input-prefix
        # ledger, never treat its reply or catalog as verified.
        self.failed_turns = OrderedDict()
        self.reservations=OrderedDict()
        self.wall_clock=wall_clock
        self.store=LocalState(state_file)
        self._restore()

    def _restore(self):
        data=self.store.load()
        if data is None:return
        try:
            secret=data["secret"]
            if not isinstance(secret,str) or not HEX_RE.fullmatch(secret):
                raise ValueError("Invalid fingerprint key")
            now=self.clock()
            wall=self.wall_clock()
            entries=OrderedDict()
            catalogs={}
            failed=OrderedDict()
            def expiry(value):
                if value is None:return now+self.lifetime
                if type(value) not in (int,float) or not math.isfinite(value):
                    raise ValueError("Invalid expiry")
                return now+min(self.lifetime,value-wall)
            def cid_ok(cid):
                return cid is None or (isinstance(cid,str) and CID_RE.fullmatch(cid))
            for row in data["entries"][-self.capacity:]:
                key,cid,expires,cat=row
                if not isinstance(key,str) or not HEX_RE.fullmatch(key) or not cid_ok(cid):
                    raise ValueError("Invalid history record")
                expires=expiry(expires)
                if expires<=now:continue
                k=bytes.fromhex(key)
                entries[k]=(cid,expires)
                if (cid and isinstance(cat,list) and len(cat)==3 and isinstance(cat[0],str)
                        and HEX_RE.fullmatch(cat[0]) and type(cat[1]) is int and 0<=cat[1]<=ContextPrism.MAX_POST_TOOL_REUSES
                        and isinstance(cat[2],str) and HEX_RE.fullmatch(cat[2])):
                    catalogs[k]=tuple(cat)
            for row in data.get("failed_turns",[])[-self.capacity:]:
                key,cid,expires,rid=row
                if not isinstance(key,str) or not HEX_RE.fullmatch(key) or not cid_ok(cid):
                    raise ValueError("Invalid failed record")
                expires=expiry(expires)
                if expires>now:
                    failed[bytes.fromhex(key)]=(cid,expires,rid if isinstance(rid,str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,128}",rid) else None)
            reservations=OrderedDict()
            for row in data.get("reservations",[])[-self.capacity:]:
                key,cid,expires,rid,base=row
                if (not isinstance(key,str) or not HEX_RE.fullmatch(key) or not cid_ok(cid)
                    or (base is not None and (not isinstance(base,str) or not HEX_RE.fullmatch(base)))):
                    raise ValueError("Invalid pending record")
                expires=expiry(expires)
                if expires>now:
                    reservations[bytes.fromhex(key)]=(cid,expires,rid if isinstance(rid,str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,128}",rid) else None,
                                                      bytes.fromhex(base) if base else None)
            self.secret=bytes.fromhex(secret)
            self.entries,self.catalogs,self.failed_turns,self.reservations=entries,catalogs,failed,reservations
            logger.info("CONTEXT_STATE_RESTORED histories=%s failed_turns=%s uncertain_turns=%s",len(entries),len(failed),len(reservations))
        except (ValueError,TypeError,KeyError,IndexError,OverflowError):
            self.store.usable=False
            logger.warning("CONTEXT_STATE_INVALID; persistent matching disabled")

    def persist(self):
        if self.store.path is None:return True
        now=self.clock()
        wall=self.wall_clock()
        def absolute(exp):
            return wall+max(0,exp-now) if math.isfinite(exp) else None
        data={"secret":self.secret.hex(),
              "entries":[[k.hex(),cid,absolute(exp),self.catalogs.get(k)]
                         for k,(cid,exp) in self.entries.items() if exp>now],
              "failed_turns":[[k.hex(),cid,absolute(exp),rid]
                         for k,(cid,exp,rid) in self.failed_turns.items() if exp>now],
              "reservations":[[k.hex(),cid,absolute(exp),rid,base.hex() if base else None]
                         for k,(cid,exp,rid,base) in self.reservations.items() if exp>now]}
        if self.store.save(data):
            logger.info("CONTEXT_STATE_SAVED histories=%s failed_turns=%s uncertain_turns=%s",len(data["entries"]),len(data["failed_turns"]),len(data["reservations"]))
            return True
        return False

    def blocked(self,scope,messages,match=None):
        if not self.reservations:return None
        now=self.clock()
        for k,r in list(self.reservations.items()):
            if r[1]<=now:del self.reservations[k]
        if not self.reservations:return None
        key=self.key(scope,messages)
        if key in self.reservations:return self.reservations[key]
        # An interrupted prior turn must not be silently replayed by a new
        # user suffix or by matching its old completed prefix.
        if match:
            base=self.key(scope,messages[:match[1]])
            for r in self.reservations.values():
                if r[3]==base:return r
        for end in range(len(messages)-1,max(0,len(messages)-17),-1):
            if messages[end].get("role")!="user":break
            r=self.reservations.get(self.key(scope,messages[:end]))
            if r:return r
        return None

    def reserve(self,scope,messages,match,cid,rid):
        if self.store.path is None:return True
        now=self.clock()
        for k,r in list(self.reservations.items()):
            if r[1]<=now:del self.reservations[k]
        if len(self.reservations)>=self.capacity:return False
        key=self.key(scope,messages)
        base=self.key(scope,messages[:match[1]]) if match else None
        self.reservations[key]=(cid,now+self.lifetime,rid,base)
        if self.persist():return True
        self.reservations.pop(key,None)
        return False

    def resolve_reservation(self,scope,messages,*,uncertain_cid=None,retain=False):
        if self.store.path is None:return
        key=self.key(scope,messages)
        old=self.reservations.get(key)
        if old is None:return
        if retain:
            if uncertain_cid and CID_RE.fullmatch(uncertain_cid):
                self.reservations[key]=(uncertain_cid,*old[1:])
        else:
            del self.reservations[key]
        if not self.persist():
            # The prior durable reservation remains conservative on disk.
            self.reservations[key]=old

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

    def failed_turn(self,scope,messages):
        if not self.failed_turns:return None
        record=self.failed_turns.get(self.key(scope,messages))
        return record if record and record[1]>self.clock() else None

    def completed_turn_recovery_delay(self,record):
        """Return remaining cooldown, or None when no safe retry is enabled.

        The durable ledger retains the exact failed prefix and original
        conversation after the short cooldown; never expire it to replay a
        full task in a new chat. Ambiguous records remain blocked.
        """
        from .completed_turn_recovery import enabled,COMPLETED_TURN_RETRY_SECONDS
        if not enabled() or not record or not record[0] or not CID_RE.fullmatch(record[0]) or not math.isfinite(self.lifetime):
            return None
        return max(0,record[1]-self.lifetime+COMPLETED_TURN_RETRY_SECONDS-self.clock())

    def remember_failed_turn(self,scope,messages,cid,request_id):
        self.forget(cid)
        key=self.key(scope,messages)
        old=self.failed_turns.get(key)
        now=self.clock()
        # Explicit independent chats with an identical failed prefix are
        # ambiguous. Do not silently attach a continuation to either.
        if old and old[1]>now and old[0]!=cid:
            self.failed_turns[key]=(None,now+self.lifetime,request_id)
        else:
            self.failed_turns[key]=(cid,now+self.lifetime,request_id)
        self.failed_turns.move_to_end(key)
        while len(self.failed_turns)>self.capacity:
            self.failed_turns.popitem(last=False)
        return self.persist()

    def match(self, scope, messages):
        # Only an exact completed-but-undecodable prefix followed by new
        # user input may continue an advanced chat. Never replay the old
        # submitted input or infer missing tool results/assistant replies.
        if self.failed_turns:
            for end in range(len(messages)-1,max(0,len(messages)-17),-1):
                if messages[end].get("role")!="user":break
                record=self.failed_turn(scope,messages[:end])
                if record:return (record[0],end) if record[0] else None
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
        if len(saved)>2 and saved[2]==instruction_signature(body):
            reference["contract_sha256"]=saved[2]
        if post_tool and saved[1]>=ContextPrism.MAX_REUSES:
            reference["refresh_deferred_for_tool_result"]=True
        return reference

    def forget(self, cid):
        changed=False
        for key in [key for key,record in self.failed_turns.items() if record[0]==cid]:
            del self.failed_turns[key]
            changed=True
        for key in [key for key, (saved, _) in self.entries.items() if saved == cid]:
            del self.entries[key]
            self.catalogs.pop(key, None)
            changed=True
        if changed:self.persist()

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
                self.catalogs[key] = (digest, catalog_reuses, instruction_signature(body))
        self.entries.move_to_end(key)
        while len(self.entries) > self.capacity:
            old_key, _ = self.entries.popitem(last=False)
            self.catalogs.pop(old_key, None)
        self.persist()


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
