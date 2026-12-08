"""Read the response to an already submitted, scoped browser request."""
from __future__ import annotations

import asyncio
import base64
import codecs
import json
import re
import time
from dataclasses import dataclass
from collections import deque

ID = re.compile(r"^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$", re.I)
MAX_BYTES = 16 * 1024 * 1024


class SSEProtocolError(ValueError):
    """Fixed diagnostic codes only; never include wire text in exceptions."""
    def __init__(self,code):
        self.code=code
        super().__init__(code)


_PATCH_OPS=frozenset(("patch","add","replace","remove","append","test"))
_PUBLIC_ROOTS=("content","status","end_turn","channel","recipient")
_EVENT_TYPES=frozenset(("input_message","error","message","delta","patch","conversation","message_stream_complete","server_ste_metadata"))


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
        # Explicitly non-public snapshots retain only routing/status
        # metadata. Their content is neither reconstructed nor exported.
        self.opaque_content = set()
        # A narrowly unsupported public array append can be superseded
        # only by a complete authoritative snapshot of the same message.
        self.pending_content_snapshots = set()
        self.ignored_nonpublic_patches = 0
        self.deferred_content_patches = 0
        self.recovered_content_snapshots = 0
        self.previous_op = None
        self.previous_path = None
        self.decoder = codecs.getincrementaldecoder("utf-8")("strict")
        self.tail = ""
        self.data = []
        self.bytes = 0
        self.done = False
        self.received_done = False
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
        self.loading_event=asyncio.Event()
        self.body_recovery=False
        self.event_count=0
        self.patch_count=0
        self.data_frames=0
        self.first_data_monotonic=None
        self.last_data_monotonic=None
        self.first_data_cdp=None
        self.last_data_cdp=None
        self.public_updates=0
        self.first_public_update_at=None
        self.last_public_update_at=None
        # Optional event-boundary projection. Store offsets, not copies of
        # every snapshot. Only the current public candidate can supply text.
        self.preserve_live_boundaries=False
        self.public_boundaries=deque()
        self.boundary_candidate=None
        self.boundary_epoch=0
        self.public_event_updates=0
        self.error_details={}
        self._event_type="unknown"
        self._patch_op="none"
        self._patch_path="none"
        self._patch_value="none"
        self._patch_depth=0

    def note_data_frame(self,timestamp=None):
        now=time.monotonic()
        self.data_frames+=1
        if self.first_data_monotonic is None:self.first_data_monotonic=now
        self.last_data_monotonic=now
        if type(timestamp) in (float,int) and 0<=timestamp<=10**12:
            if self.first_data_cdp is None:self.first_data_cdp=timestamp
            self.last_data_cdp=timestamp

    def live_diagnostics(self):
        def span(a,b):
            return round(max(0,b-a)*1000,3) if a is not None and b is not None else None
        return {"sse_data_frames":self.data_frames,
                "sse_data_cdp_span_ms":span(self.first_data_cdp,self.last_data_cdp),
                "sse_data_arrival_span_ms":span(self.first_data_monotonic,self.last_data_monotonic),
                "sse_public_updates":self.public_updates,
                "sse_public_event_updates":self.public_event_updates,
                "sse_public_update_span_ms":span(self.first_public_update_at,self.last_public_update_at),
                "sse_first_public_to_done_ms":span(self.first_public_update_at,self.done_at)}

    def fail(self, reason):
        if not self.done and not self.failed:
            self.failed = reason
            self.changed.set()

    def protocol_failure(self,code,**extra):
        if self.failed or self.done:return
        self.error_details={"sse_error_kind":code,"sse_event_index":self.event_count,
                            "sse_patch_index":self.patch_count,"sse_event_type":self._event_type,
                            "sse_patch_op":self._patch_op,"sse_patch_path":self._patch_path,
                            "sse_value_type":self._patch_value,"sse_patch_depth":self._patch_depth,
                            "sse_bytes":self.bytes,**extra}
        self.fail("unsupported_or_invalid_sse")

    def _conversation(self, cid):
        if cid is None:
            return
        if not isinstance(cid, str) or not ID.fullmatch(cid):
            raise SSEProtocolError("invalid_conversation_identity")
        if (self.expected_conversation and cid != self.expected_conversation) or (self.conversation_id and cid != self.conversation_id):
            raise SSEProtocolError("conversation_identity_changed")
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
                        if self.preserve_live_boundaries and not self.done and not self.failed:
                            self._remember_public_boundary()
                elif line.startswith("data:"):
                    self.data.append(line[5:].lstrip(" "))
        except SSEProtocolError as exc:
            self.protocol_failure(exc.code)
        except UnicodeError:
            self.protocol_failure("invalid_utf8")
        except json.JSONDecodeError as exc:
            self.protocol_failure("invalid_event_json",sse_json_offset=exc.pos)
        except KeyError:
            self.protocol_failure("patch_missing_key")
        except IndexError:
            self.protocol_failure("patch_index_out_of_bounds")
        except (ValueError,TypeError,AttributeError,RecursionError):
            self.protocol_failure("invalid_event_structure")
        self.changed.set()

    @staticmethod
    def _index(parent,key,*,allow_end=False):
        if key=="-" and allow_end:return len(parent)
        if not re.fullmatch(r"0|[1-9][0-9]{0,8}",key):
            raise SSEProtocolError("invalid_array_index")
        i=int(key)
        if i>len(parent) or (i==len(parent) and not allow_end):
            raise SSEProtocolError("patch_index_out_of_bounds")
        return i

    @staticmethod
    def _value_kind(value):
        if value is None:return "null"
        return {str:"string",list:"array",dict:"object",bool:"boolean",int:"number",float:"number"}.get(type(value),"other")

    @staticmethod
    def _explicit_nonpublic(msg):
        author=msg.get("author")
        role=author.get("role") if isinstance(author,dict) else None
        channel=msg.get("channel")
        recipient=msg.get("recipient")
        return ((isinstance(role,str) and role!="assistant")
                or (isinstance(channel,str) and channel!="final")
                or (isinstance(recipient,str) and recipient!="all"))

    @staticmethod
    def _public_route(msg):
        author=msg.get("author")
        return (isinstance(author,dict) and author.get("role")=="assistant"
                and msg.get("channel") in (None,"final") and msg.get("recipient")=="all")

    @classmethod
    def _complete_public_content(cls,msg):
        if not cls._public_route(msg):return False
        c=msg.get("content")
        return (isinstance(c,dict) and c.get("content_type")=="text"
                and isinstance(c.get("parts"),list)
                and all(isinstance(x,str) for x in c["parts"]))

    def _unverified_public_content(self):
        return bool(self.pending_content_snapshots or any(
            self._public_route(self.messages[mid])
            for mid in self.opaque_content if mid in self.messages))

    def _patch(self,obj,inherited=False,depth=0):
        self.patch_count+=1
        self._patch_depth=depth
        self._patch_op=self._patch_path=self._patch_value="none"
        if depth>16:
            raise SSEProtocolError("patch_depth_limit")
        if not isinstance(obj,dict):
            raise SSEProtocolError("invalid_patch_object")
        op=obj.get("o",self.previous_op if inherited else None)
        path=obj.get("p",self.previous_path if inherited else None)
        v=obj.get("v")
        self._patch_op=op if isinstance(op,str) and op in _PATCH_OPS else "unknown"
        self._patch_value=self._value_kind(v)
        if path=="":self._patch_path="root"
        elif isinstance(path,str) and path.startswith("/message/"):
            root=path.split("/",3)[2]
            self._patch_path=root if root in _PUBLIC_ROOTS else "identity" if root in ("id","author") else "other_message"
        elif isinstance(path,str):self._patch_path="other"
        if inherited:self.previous_op,self.previous_path=op,path
        if op=="patch":
            if not isinstance(v,list):raise SSEProtocolError("invalid_patch_list")
            for x in v:self._patch(x,depth=depth+1)
            return
        if path=="" and op in ("add","replace"):
            if not isinstance(v,dict):raise SSEProtocolError("invalid_root_snapshot")
            self._conversation(v.get("conversation_id"))
            if v.get("error") or v.get("error_code"):raise SSEProtocolError("upstream_error_event")
            msg=v.get("message")
            if not isinstance(msg,dict) or not isinstance(msg.get("id"),str):
                raise SSEProtocolError("missing_message")
            old=self.messages.get(msg["id"])
            if old is not None and (old.get("author") or {}).get("role")!=(msg.get("author") or {}).get("role"):
                raise SSEProtocolError("message_author_changed")
            mid=msg["id"]
            if self._explicit_nonpublic(msg):
                # Discard internal content entirely, including any thought
                # or tool text. A later channel patch alone cannot expose it.
                self.opaque_content.add(mid)
                msg={k:msg[k] for k in ("id","author","channel","recipient","status","end_turn") if k in msg}
                if mid in self.pending_content_snapshots:
                    self.pending_content_snapshots.remove(mid)
                    self.recovered_content_snapshots+=1
            elif self._complete_public_content(msg):
                self.opaque_content.discard(mid)
                if mid in self.pending_content_snapshots:
                    self.pending_content_snapshots.remove(mid)
                    self.recovered_content_snapshots+=1
            # A partial root replacement is not proof of recovered content.
            self.current=msg
            self.messages[mid]=msg
            return
        if not isinstance(path,str):raise SSEProtocolError("invalid_patch_path")
        if not path.startswith("/message/"):
            # Never apply operations to unrelated state. Unknown operations
            # affecting the root or conversation identity are not ignorable.
            if path in ("","/message","/conversation_id"):
                raise SSEProtocolError("unsupported_root_operation")
            return
        root=path.split("/",3)[2]
        if root in ("id","author"):
            raise SSEProtocolError("message_identity_patch")
        if root not in _PUBLIC_ROOTS:
            return
        if self.current is None:raise SSEProtocolError("patch_without_message")
        if op not in _PATCH_OPS:raise SSEProtocolError("unsupported_patch_operation")
        if re.search(r"~(?![01])",path):raise SSEProtocolError("invalid_json_pointer")
        keys=[x.replace("~1","/").replace("~0","~") for x in path.split("/")[2:]]
        if len(keys)>32:raise SSEProtocolError("patch_path_depth_limit")
        mid=self.current["id"]
        if root=="content" and mid in self.opaque_content:
            self.ignored_nonpublic_patches+=1
            return
        if root=="content" and mid in self.pending_content_snapshots:
            # Do not try to build an answer from a missing baseline.
            # Only a complete same-ID root snapshot may restore it.
            return
        parent=self.current
        try:
            for key in keys[:-1]:
                if isinstance(parent,list):parent=parent[self._index(parent,key)]
                elif isinstance(parent,dict):parent=parent[key]
                else:raise SSEProtocolError("patch_parent_type")
            key=keys[-1]
            if isinstance(parent,list):key=self._index(parent,key,allow_end=op=="add")
            elif not isinstance(parent,dict):raise SSEProtocolError("patch_parent_type")
            if op=="append":old=parent[key]
        except KeyError:
            if (root=="content" and op=="append" and isinstance(v,(str,list))
                    and self._public_route(self.current)):
                # A missing baseline for either a text or array append is
                # not proof of an empty value. Quarantine this message's
                # content, keep receiving identity/status/DONE, and require
                # a complete same-ID snapshot or anchored terminal recovery.
                self.pending_content_snapshots.add(mid)
                self.deferred_content_patches+=1
                return
            raise
        if op=="append":
            if isinstance(old,str) and isinstance(v,str):parent[key]=old+v
            elif isinstance(old,list) and isinstance(v,list):old.extend(v)
            elif isinstance(old,dict) and isinstance(v,dict):old.update(v)
            else:raise SSEProtocolError("unsupported_append_type")
        elif op=="replace":
            # A replace cannot create a missing path.
            if isinstance(parent,dict) and key not in parent:raise SSEProtocolError("patch_missing_key")
            parent[key]=v
        elif op=="add":
            if isinstance(parent,list):parent.insert(key,v)
            else:parent[key]=v
        elif op=="remove":del parent[key]
        elif op=="test":
            # RFC 6902 test is read-only. Compare JSON representations so a
            # boolean never equals an integer; reject an unsuccessful test.
            actual=parent[key]
            if json.dumps(actual,sort_keys=True,allow_nan=False)!=json.dumps(v,sort_keys=True,allow_nan=False):
                raise SSEProtocolError("patch_test_failed")
        else:raise SSEProtocolError("unsupported_patch_operation")
        if root in ("channel","recipient") and self._explicit_nonpublic(self.current):
            self.opaque_content.add(mid)
            self.current.pop("content",None)

    def event(self, data):
        if self.failed or self.done:
            return
        self.event_count+=1
        self._event_type="unknown"
        self._patch_op=self._patch_path=self._patch_value="none"
        self._patch_depth=0
        if self.first_event_at is None:
            self.first_event_at=time.monotonic()
        if data == "[DONE]":
            self.received_done=True
            self.done_at=time.monotonic()
            self.done_wall_ns=time.time_ns()
            if self._unverified_public_content():
                raise SSEProtocolError("content_snapshot_unverified")
            self.done = True
            self.changed.set()
            return
        from .json_bridge import strict_loads
        obj = strict_loads(data)
        if not isinstance(obj,dict):
            # Protocol metadata may be scalar; never treat it as content.
            self._event_type="scalar"
            return
        typ=obj.get("type")
        self._event_type=typ if isinstance(typ,str) and typ in _EVENT_TYPES else "other"
        self._conversation(obj.get("conversation_id"))
        if obj.get("error") or obj.get("error_code") or typ=="error":
            raise SSEProtocolError("upstream_error_event")
        if obj.get("type") == "input_message":
            inp = obj.get("input_message")
            if isinstance(inp, dict) and isinstance(inp.get("id"), str):
                incoming=inp["id"]
                if self.input_id is not None and incoming != self.input_id:
                    raise SSEProtocolError("input_identity_changed")
                self.input_id = incoming
        if "v" in obj and ("p" in obj or "o" in obj or self.previous_op):
            self._patch(obj, inherited=True)
        elif isinstance(obj.get("message"), dict):
            self._patch({"p":"","o":"add","v":obj})

    def recovery_eligible(self,captured_id):
        return (self.received_done and bool(self.conversation_id) and bool(captured_id)
                and (not self.expected_conversation or self.expected_conversation==self.conversation_id)
                and (self.input_id is None or self.input_id==captured_id)
                and (self.failed=="terminal_assistant_unverified"
                     or (self.failed=="unsupported_or_invalid_sse"
                         and self.error_details.get("sse_error_kind")=="content_snapshot_unverified")))

    def recovery_message_ids(self):
        """Observed public-route message identities, never their contents."""
        return tuple(m["id"] for m in self.messages.values() if self._public_route(m))

    def recovery_message_id(self):
        ids=self.recovery_message_ids()
        return ids[0] if len(ids)==1 else None

    def result(self, captured_id):
        if not self.done or self.failed or self._unverified_public_content() or not self.conversation_id or not captured_id:
            return None
        if self.input_id is not None and self.input_id != captured_id:
            return None
        candidates = []
        for m in self.messages.values():
            if not isinstance(m.get("author"),dict):continue
            if (m.get("author") or {}).get("role") != "assistant" or m.get("channel") not in (None,"final") or m.get("recipient") != "all":
                continue
            if m.get("status") != "finished_successfully" or m.get("end_turn") is not True:
                continue
            c = m.get("content") or {}
            if not isinstance(c,dict):continue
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
        if self._unverified_public_content() or not self.conversation_id or not captured_id or (self.input_id is not None and self.input_id != captured_id):
            return None
        candidates = []
        for m in self.messages.values():
            if not isinstance(m.get("author"),dict):continue
            if ((m.get("author") or {}).get("role") != "assistant"
                    or m.get("channel") != "final" or m.get("recipient") != "all"):
                continue
            c = m.get("content") or {}
            if not isinstance(c,dict):continue
            parts = c.get("parts")
            if c.get("content_type") == "text" and isinstance(parts,list) and all(isinstance(x,str) for x in parts):
                candidates.append((m["id"], "\n".join(parts)))
        return candidates[0] if len(candidates) == 1 else None

    def _remember_public_boundary(self):
        # Record boundaries of successfully parsed *public* events only.
        # The real captured input identity is checked again by the consumer.
        candidate=self._live_candidate(self.input_id or "pending")
        old=self.boundary_candidate
        if candidate==old:return
        if old is not None and (candidate is None or candidate[0]!=old[0]
                                or not candidate[1].startswith(old[1])):
            self.boundary_epoch+=1
            self.public_boundaries.clear()
        self.boundary_candidate=candidate
        if candidate and candidate[1]:
            if len(self.public_boundaries)>=4096:
                # Coalesce excess queued boundaries, never lose actual text.
                self.public_boundaries.clear()
            self.public_boundaries.append(len(candidate[1]))
            self.public_event_updates+=1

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
        preserve=self.preserve_live_boundaries and live and revisions
        epoch=self.boundary_epoch
        while not self.failed:
            # Once DONE has arrived, leave the remaining content to full
            # JSON validation. Draining unvalidated terminal deltas here
            # could prevent a safe format repair of a wholly buffered reply.
            if self.done:
                break
            if live:
                candidate = self._live_candidate(captured_id)
                changed = message_id is not None and (
                    not candidate or candidate[0] != message_id or not candidate[1].startswith(emitted)
                    or (preserve and epoch!=self.boundary_epoch))
                if preserve:epoch=self.boundary_epoch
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
                    end=len(candidate[1])
                    if preserve:
                        if rebase_pending:
                            self.public_boundaries.clear()
                        else:
                            while self.public_boundaries and self.public_boundaries[0]<=len(emitted):
                                self.public_boundaries.popleft()
                            if self.public_boundaries:
                                end=min(end,self.public_boundaries.popleft())
                    delta = candidate[1] if rebase_pending else candidate[1][len(emitted):end]
                    emitted = candidate[1][:end]
                    replacement = rebase_pending
                    rebase_pending = False
                    self.public_updates+=1
                    self.last_public_update_at=time.monotonic()
                    if self.first_public_update_at is None:self.first_public_update_at=self.last_public_update_at
                    yield RawUpdate(delta, replacement) if revisions else delta
                    # Re-evaluate on resumption: producer may have received
                    # more SSE events while the client was applying backpressure.
                    continue
            if self.done:break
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
