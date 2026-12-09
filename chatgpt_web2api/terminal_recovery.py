"""Read-only final-public-answer reconciliation after a witnessed SSE DONE."""
import asyncio
import os
import time

# Use the existing authenticated conversation GET in the same owned page.
# Only the active branch and exact captured user-message ID are eligible.
# Nothing from non-public channels is returned to the Python process.
PUBLIC_FINAL_JS=r"""
(async()=>{
 const D=__D;
 const route=()=>location.origin==="https://chatgpt.com" &&
    location.pathname.replace(/\/$/,"")==="/c/"+D.cid;
 const reject=(status,extra={})=>JSON.stringify({status,...extra});
 const sameDoc=()=>Number.isFinite(D.doc)&&performance.timeOrigin===D.doc;
 if(!route())return reject("route_mismatch");
 if(!sameDoc())return reject("document_changed");
 const before=document;
 let r;
 try{
   r=await fetch("/backend-api/conversation/"+D.cid+"?offset=0&limit=50",{
       method:"GET",headers:{"Authorization":"Bearer "+D.token},
       redirect:"error",cache:"no-store"});
 }catch(e){return reject("fetch_failed");}
 if(!route())return reject("route_mismatch");
 if(document!==before||!sameDoc())return reject("document_changed");
 if(!r.ok)return JSON.stringify({status:"http_error",http_status:r.status,
                                retry_after:r.headers.get("Retry-After")});
 let c;
 try{c=await r.json();}catch(e){return reject("invalid_mapping");}
 if(!route())return reject("route_mismatch");
 if(document!==before||!sameDoc())return reject("document_changed");
 if(!c||typeof c!=="object"||!c.mapping||typeof c.mapping!=="object"||
     typeof c.current_node!=="string")return reject("invalid_mapping");
 if((c.conversation_id!=null&&c.conversation_id!==D.cid)||
    (c.id!=null&&c.id!==D.cid))return reject("identity_mismatch");
 const map=c.mapping;
 const own=(k)=>Object.prototype.hasOwnProperty.call(map,k);
 const keys=Object.keys(map);
 if(keys.length>10000)return reject("invalid_mapping");
 const users=keys.filter(k=>map[k]?.message?.id===D.uid);
 if(users.length!==1||map[users[0]]?.message?.author?.role!=="user")
   return reject("anchor_unverified");
 const seen=new Set(),publicIds=new Set();
 const terminals=[],publicNodes=[];
 let cur=c.current_node, found=false;
 // Follow only the selected branch, never siblings or the last message
 // by timestamp. A later user message means the conversation advanced.
 for(let i=0;i<512&&typeof cur==="string";i++){
   if(seen.has(cur)||!own(cur))return reject("branch_unverified");
   seen.add(cur);
   const node=map[cur],m=node?.message;
   if(cur===users[0]){
     if(m?.id!==D.uid||m?.author?.role!=="user")return reject("anchor_unverified");
     found=true;break;
   }
   if(m?.author?.role==="user")return reject("conversation_advanced");
   if(m?.author?.role==="assistant"&&m.channel==="final"&&m.recipient==="all"){
     if(typeof m.id!=="string"||!m.id||m.id.length>128)
       return reject("assistant_identity_unverified");
     if(publicIds.has(m.id))return reject("assistant_identity_ambiguous");
     publicIds.add(m.id);
     publicNodes.push({m,key:cur});
     if(m.end_turn===true&&m.status==="finished_successfully")
       terminals.push({m,key:cur});
   }
   cur=node?.parent;
 }
 if(!found)return reject("anchor_unverified");
 // The selected branch is anchored to the exact submitted user.
 // No text from an earlier turn, a sibling, or a nonpublic node.
 // Earlier completed nodes on this path are ancestors, not competing leaves.
 // Only the authoritative selected current node may supply recovered text.
 if(terminals.length>1&&!D.allow_current_terminal)return reject("multiple_public_terminals");
 const current=publicNodes.find(x=>x.key===c.current_node);
 if(!current){
   if(terminals.length)return reject("terminal_not_current");
   // A selected user/intermediate node may precede the persisted final.
   // Return only a fixed status, never nonpublic content or metadata.
   return reject("public_terminal_pending");
 }
 const {m,key}=current;
 if(keys.filter(k=>map[k]?.message?.id===m.id).length!==1)
   return reject("assistant_identity_ambiguous");
 if(D.mid&&m.id!==D.mid)return reject("assistant_identity_mismatch");
 if(Array.isArray(D.observed_mids)&&D.observed_mids.length&&!D.observed_mids.includes(m.id))
   return reject("assistant_identity_not_observed");
 const priorCount=terminals.filter(x=>x.key!==key).length;
 if(priorCount&&!D.allow_current_terminal)return reject("terminal_not_current");
 if(m.status!=="finished_successfully"){
   if(m.status==="in_progress"||m.status==null)
     return reject("public_status_pending",{mid:m.id});
   return reject("public_status_failed");
 }
 if(m.end_turn!==true)return reject("public_end_turn_pending",{mid:m.id});
 if(m.content?.content_type!=="text"||!Array.isArray(m.content.parts)||
    !m.content.parts.every(x=>typeof x==="string"))
   return reject("non_text_terminal");
 const text=m.content.parts.join("\n");
 if(text.length>D.max_chars)return reject("terminal_size_limit");
 if(!text.trim()){
   // EmptyTerminalGuard: an empty, completed current node can follow the
   // actual answer. Never select siblings, earlier turns, incomplete nodes,
   // or one of several nonempty finals. Require direct parent adjacency,
   // observed identities and repeated stable empty-terminal snapshots.
   const pending=()=>reject("public_text_pending",{mid:m.id});
   if(!D.inspect_empty_terminal||!D.allow_current_terminal||
      !Array.isArray(D.observed_mids)||!D.observed_mids.includes(m.id))
     return pending();
   const nonempty=[];
   for(const node of publicNodes){
     const x=node.m;
     if(!D.observed_mids.includes(x.id)||
        keys.filter(k=>map[k]?.message?.id===x.id).length!==1||
        x.status!=="finished_successfully"||x.end_turn!==true||
        x.content?.content_type!=="text"||!Array.isArray(x.content.parts)||
        !x.content.parts.every(p=>typeof p==="string"))return pending();
     const t=x.content.parts.join("\n");
     if(t.length>D.max_chars)return pending();
     if(t.trim())nonempty.push({mid:x.id,key:node.key,text:t});
   }
   if(nonempty.length!==1||map[key]?.parent!==nonempty[0].key)return pending();
   const candidate=nonempty[0];
   if(!D.allow_empty_terminal||D.mid!==m.id||
      D.empty_candidate_mid!==candidate.mid)
     return reject("public_text_pending",{mid:m.id,empty_candidate_mid:candidate.mid});
   return JSON.stringify({status:"matched_empty_terminal",cid:D.cid,uid:D.uid,
      mid:candidate.mid,empty_mid:m.id,text:candidate.text,prior_public_terminals:priorCount});
 }
 return JSON.stringify({status:"matched",cid:D.cid,uid:D.uid,mid:m.id,text,prior_public_terminals:priorCount});
})()
""".strip()

# Only an anchored branch with incomplete publication is retryable.
# Never retry auth, rate limits, invalid shapes, identity or transport errors.
RECONCILIATION_DELAYS=(0.4,1.0,2.0)
RECONCILIATION_BUDGET=12
PENDING_STATUSES=frozenset(("public_terminal_pending","public_status_pending",
                            "public_end_turn_pending","public_text_pending"))
STATUS=PENDING_STATUSES|frozenset(("route_mismatch","document_changed","fetch_failed",
    "invalid_mapping","identity_mismatch","anchor_unverified","branch_unverified",
    "conversation_advanced","non_text_terminal","assistant_identity_unverified",
    "assistant_identity_mismatch","assistant_identity_not_observed","assistant_identity_ambiguous",
    "multiple_public_terminals","terminal_not_current",
    "terminal_size_limit","public_status_failed","http_error","matched","matched_empty_terminal"))


async def reconcile_terminal_public_snapshot(driver,network,scope,captured_id,original_socket,deadline,*,allow_empty_terminal=False):
    """Bounded same-document GETs after witnessed DONE, never another send."""
    from .network_reply import ID
    from .json_bridge import strict_loads,MAX_REPLY,reply_object
    from .cdp_driver import AuthExpiredError,RateLimitError
    from .navigation_watch import retry_seconds
    from .kestrel import audit_event
    if os.getenv("KESTREL_TERMINAL_RECOVERY","1")!="1" or not network.recovery_eligible(captured_id):
        return None
    cid=network.conversation_id
    if not isinstance(captured_id,str) or not ID.fullmatch(captured_id) or not ID.fullmatch(cid):
        return None
    wire_id=scope.observed_request_id
    def same():
        return (driver.is_connected and driver._ws is original_socket
            and driver._target_id==scope.target_id and not scope._closed
            and scope is driver._identity_listener._active_scope
            and not getattr(scope,"input_integrity_unverified",True)
            and scope.send_posts==1 and bool(wire_id) and scope.observed_request_id==wire_id
            and scope.observed_status==200)
    if not same():return None
    budget=min(RECONCILIATION_BUDGET,deadline-time.monotonic())
    if budget<1:return None
    stop_at=time.monotonic()+budget
    started=time.monotonic()
    status="fetch_failed"
    attempts=0
    pinned_mid=network.recovery_message_id()
    observed_mids=network.recovery_message_ids()
    if len(observed_mids)>128 or any(not isinstance(x,str) or not x or len(x)>128 for x in observed_mids):
        return None
    allow_current_terminal=os.getenv("KESTREL_CURRENT_TERMINAL_SELECTION","1")=="1"
    inspect_empty_terminal=(allow_empty_terminal and allow_current_terminal
                            and os.getenv("KESTREL_EMPTY_TERMINAL_GUARD","1")=="1"
                            and len(observed_mids)>=2)
    empty_candidate_mid=None
    empty_observations=0
    delays=RECONCILIATION_DELAYS if os.getenv("KESTREL_TERMINAL_SNAPSHOT_RECONCILIATION","1")=="1" else ()
    audit_event("terminal_recovery_started",reason=network.failed,
                sse_error_kind=network.error_details.get("sse_error_kind"),
                max_attempts=1+len(delays),budget_seconds=round(budget,3),
                assistant_id_pinned=bool(pinned_mid),observed_public_ids=len(observed_mids),
                current_terminal_selection=allow_current_terminal,empty_terminal_guard=inspect_empty_terminal)

    def remaining():
        return min(stop_at,deadline)-time.monotonic()

    async def verify_page(doc=None):
        if not same():return "identity_mismatch"
        if not driver._is_url_at_conversation(await driver._js_strict("location.href",timeout=min(3,remaining())),cid):
            return "route_mismatch"
        if not same():return "identity_mismatch"
        value=await driver._js_strict("performance.timeOrigin",timeout=min(3,remaining()))
        if type(value) not in (int,float) or not 0<value<10**16:return "document_changed"
        if doc is not None and value!=doc:return "document_changed"
        if not same():return "identity_mismatch"
        return value

    try:
        async with asyncio.timeout(budget):
            doc=await verify_page()
            if isinstance(doc,str):
                status=doc;return None
            token=await driver.ensure_token()
            if not token or not same():return None
            for index in range(1+len(delays)):
                if index:
                    pause=delays[index-1]
                    if remaining()<pause+0.5:return None
                    await asyncio.sleep(pause)
                    verified=await verify_page(doc)
                    if isinstance(verified,str):
                        status=verified;return None
                if remaining()<0.5:return None
                if not same():
                    status="identity_mismatch";return None
                attempts+=1
                allow_empty_now=(inspect_empty_terminal and index==len(delays)
                                 and empty_observations>=2 and bool(pinned_mid))
                raw=await driver._js_with_data_strict(PUBLIC_FINAL_JS,
                    {"cid":cid,"uid":captured_id,"mid":pinned_mid,"doc":doc,
                     "observed_mids":list(observed_mids),"allow_current_terminal":allow_current_terminal,
                     "inspect_empty_terminal":inspect_empty_terminal,
                     "allow_empty_terminal":allow_empty_now,"empty_candidate_mid":empty_candidate_mid,
                     "token":token,"max_chars":MAX_REPLY},timeout=remaining())
                verified=await verify_page(doc)
                if isinstance(verified,str):
                    status=verified;return None
                if not isinstance(raw,str) or len(raw)>MAX_REPLY*6+4096:
                    status="invalid_mapping";return None
                obj=strict_loads(raw)
                if not isinstance(obj,dict):
                    status="invalid_mapping";return None
                label=obj.get("status")
                status=label if isinstance(label,str) and label in STATUS else "invalid_mapping"
                audit_event("terminal_snapshot_reconciliation_attempt",attempt=attempts,
                            outcome=status,elapsed_ms=round((time.monotonic()-started)*1000,3))
                if status=="http_error":
                    if obj.get("http_status")==401:
                        status="auth_expired";raise AuthExpiredError()
                    if obj.get("http_status")==429:
                        status="rate_limited"
                        raise RateLimitError("Conversation reconciliation rate limited",
                            retry_after=retry_seconds({"Retry-After":obj.get("retry_after")}))
                    return None
                if status in PENDING_STATUSES:
                    mid=obj.get("mid")
                    if status!="public_terminal_pending":
                        if (not isinstance(mid,str) or not mid or len(mid)>128
                                or (pinned_mid and mid!=pinned_mid)
                                or (observed_mids and mid not in observed_mids)):
                            status="assistant_identity_mismatch";return None
                        pinned_mid=mid
                    candidate=obj.get("empty_candidate_mid")
                    if (inspect_empty_terminal and status=="public_text_pending"
                            and isinstance(candidate,str) and candidate in observed_mids and candidate!=mid):
                        empty_observations=empty_observations+1 if candidate==empty_candidate_mid else 1
                        empty_candidate_mid=candidate
                    else:
                        empty_observations=0
                        empty_candidate_mid=None
                    continue
                if status not in ("matched","matched_empty_terminal"):return None
                empty_recovered=status=="matched_empty_terminal"
                text=obj.get("text")
                mid=obj.get("mid")
                if (obj.get("cid")!=cid or obj.get("uid")!=captured_id
                        or not isinstance(mid,str) or not mid or len(mid)>128
                        or (not empty_recovered and pinned_mid and mid!=pinned_mid)
                        or (observed_mids and mid not in observed_mids) or not isinstance(text,str)
                        or not text.strip() or len(text)>MAX_REPLY):
                    status="identity_mismatch";return None
                prior=obj.get("prior_public_terminals",0)
                if type(prior) is not int or not 0<=prior<=511 or (prior and not allow_current_terminal):
                    status="invalid_mapping";return None
                if empty_recovered:
                    if (not allow_empty_now or obj.get("empty_mid")!=pinned_mid
                            or pinned_mid not in observed_mids or mid!=empty_candidate_mid
                            or mid==pinned_mid or prior<1):
                        status="identity_mismatch";return None
                    # A previous prose message is not a replacement JSON
                    # response. Do not repair, scan or concatenate fragments.
                    # Full tool/schema and emitted-prefix checks remain in API.
                    try:
                        envelope=reply_object(text)
                    except (ValueError,TypeError,RecursionError):
                        status="empty_terminal_invalid_envelope";return None
                    if (not isinstance(envelope,dict) or "content" not in envelope
                            or "tool_calls" not in envelope or set(envelope)-{"content","tool_calls","refusal"}
                            or not isinstance(envelope["tool_calls"],list)
                            or (envelope["content"] is not None and not isinstance(envelope["content"],str))):
                        status="empty_terminal_invalid_envelope";return None
                    from .kestrel import active_trace
                    trace=active_trace.get()
                    if trace is not None:trace["bridge_empty_terminal_recovered"]=True
                    audit_event("empty_terminal_guard",outcome="recovered",
                                prior_public_terminals=prior,observed_public_ids=len(observed_mids),
                                empty_observations=empty_observations)
                audit_event("terminal_current_node_selected",prior_public_terminals=prior,
                            observed_public_ids=len(observed_mids),assistant_id_pinned=bool(pinned_mid))
                return cid,text
            return None
    except (AuthExpiredError,RateLimitError):raise
    except TimeoutError:
        status="reconciliation_timeout"
        return None
    except Exception:
        status="fetch_failed"
        return None
    finally:
        audit_event("terminal_recovery_finished",outcome=status,attempts=attempts,
                    elapsed_ms=round((time.monotonic()-started)*1000,3),
                    assistant_id_pinned=bool(pinned_mid))


# Compatibility for existing internal integrations and tests.
recover_terminal=reconcile_terminal_public_snapshot
