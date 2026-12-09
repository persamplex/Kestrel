"""Stable, redacted error envelopes; never imply that an uncertain send is safe to replay."""
from aiohttp import web
from .kestrel import active_trace

def state():
    trace=active_trace.get() or {}
    marks=trace.get("marks",{})
    if "submitted" in marks:
        submitted=True
    elif "send_attempt" in marks:
        submitted=None
    else:
        submitted=False
    stage=next((label for key,label in (
        ("submitted","response"),("send_attempt","sendMessage"),("send_start","send_readiness"),
        ("validation_end","pre_send"),("model_validation_end","privacy"),("validation_start","model_picker"),
        ("navigation_start","navigation"),("recovery_start","recovery"),
        ("pool_acquire_start","pool_acquire"),("queue_enter","queue")) if key in marks),"request")
    return trace,stage,submitted

def make_error(status,code,message,*,stage=None,submitted="auto",headers=None,**details):
    trace,current_stage,current_submitted=state()
    if submitted=="auto": submitted=current_submitted
    payload={"code":code,"type":"rate_limit_exceeded" if status==429 else "server_error",
             "message":message,"param":None,"request_id":trace.get("id"),"stage":stage or current_stage,
             "message_submitted":submitted,"retryable":False,"http_status":status,**details}
    return web.json_response({"error":payload},status=status,headers={**(headers or {}),"x-should-retry":"false"})

def classify(exc):
    from .cdp_driver import (AuthExpiredError,CloudflareChallengeError,CDPReconnectError,
                             CDPJSError,SendReadinessError,GenerationStuckError,RateLimitError)
    from .model_modes import ModelPickerUnavailable,ForegroundUnavailable,ModeUnavailable
    from .network_reply import NetworkReplyError
    from .json_bridge import BridgeError,PromptTooLarge
    from .breakers import CircuitOpenError
    from .cross_process_lock import LockAcquisitionError
    from .lock_resolver import OwnedTabRequiredError
    from .stage_deadline import StageDeadline
    from .kestrel import QueueDeadline
    from .async_dispatch import QueueTimeout, Busy
    from websockets.exceptions import ConnectionClosed
    from aiohttp import ClientConnectionError
    trace,stage,submitted=state()
    if isinstance(exc,CloudflareChallengeError):
        return 503,"cloudflare_challenge","Cloudflare verification is required; complete it manually in the browser.",{}
    if isinstance(exc,AuthExpiredError):
        return 401,"auth_required","ChatGPT session is missing or expired; sign in manually in the browser.",{}
    if isinstance(exc,RateLimitError):
        extra={"retry_after":exc.retry_after}
        if exc.source:
            extra.update(rate_limit_source=exc.source,retry_after_estimated=exc.retry_after_estimated)
        if exc.not_submitted and submitted is not True:
            extra["submitted"]=False
        return 429,"rate_limit_exceeded","ChatGPT message or request limit reached.",extra
    if isinstance(exc,PromptTooLarge):
        return 413,"prompt_too_large","Complete prompt exceeds the configured browser input budget.",{
            "stage":"pre_send", "budget_unit":exc.unit,
            "prompt_"+exc.unit:exc.size,"budget_"+exc.unit:exc.budget}
    if isinstance(exc,NetworkReplyError):
        reason=exc.reason
        extra={"reason":reason,"network_request_id":exc.network_request_id,"conversation_id":exc.conversation_id}
        # Only the parser's fixed diagnostic classifications/counters.
        for key in ("sse_error_kind","sse_event_index","sse_patch_index","sse_patch_op",
                    "sse_patch_path","sse_value_type","ignored_nonpublic_patches",
                    "deferred_content_patches","recovered_content_snapshots"):
            value=getattr(exc,"sse_details",{}).get(key)
            if type(value) is int or (isinstance(value,str) and len(value)<=80):
                extra[key]=value
        helper=getattr(exc,"helper_report",{})
        if helper.get("helper_code"): extra["helper_code"]=helper["helper_code"]
        if helper.get("helper_stage"): extra["helper_stage"]=helper["helper_stage"]
        if "sent" in helper: extra["helper_sent"]=helper["sent"]
        if reason=="send_helper_unavailable_or_busy" or "helper_not_ready" in reason or (helper.get("helper_code")=="BUSY" and "send_helper_" in reason):
            return 503,"send_helper_unavailable","sendMessage helper or editable composer is unavailable or busy.",extra
        if reason in ("conversation_identity_unverified","conversation_route_unverified"):
            return 502,reason,"The completed browser reply could not be tied to the requested conversation URL. No automatic replay.",extra
        if reason=="network_listener_unavailable":
            return 503,"network_listener_unavailable","Browser network listener could not be armed.",extra
        if "transport_error" in reason or reason=="browser_disconnected":
            return 503,"browser_disconnected","Browser transport failed during sendMessage; submission is uncertain.",extra
        if "submission_timeout" in reason or ("send_helper_" in reason and helper.get("helper_code") in ("TIMEOUT","SEND_TIMEOUT")):
            return 504,"send_message_timeout","sendMessage did not return within its deadline; submission is uncertain.",extra
        if "javascript_exception" in reason or "send_helper_cdp_error" in reason or "send_helper_failed" in reason:
            return 502,"send_message_failed","sendMessage returned an error; submission could not be verified.",extra
        if reason=="upstream_payload_too_large":
            extra["upstream_http_status"]=413
            return 413,"upstream_payload_too_large","Upstream rejected the browser request because its payload was too large.",extra
        if reason=="upstream_forbidden":
            return 403,"upstream_forbidden","Upstream refused the send with HTTP 403; Cloudflare verification was not confirmed.",extra
        if reason=="message_identity_unverified:literal_composer_draft_unverified":
            return 503,"literal_composer_unavailable","The literal JSON draft could not be verified.",extra
        if reason=="message_identity_unverified:input_guard_literal_mismatch":
            return 502,"literal_input_mismatch","The browser POST did not preserve the exact literal JSON.",extra
        if reason.startswith("message_identity_unverified"):
            return 502,"send_message_unverified","sendMessage submission could not be correlated with a unique network request.",extra
        if reason in ("stream_timeout","stream_not_started","stream_idle_timeout","hard_timeout"):
            return 504,"response_timeout","The correlated response stream exceeded its deadline.",extra
        return 502,"network_reply_failed","The correlated network response did not complete successfully.",extra
    if isinstance(exc,(CDPReconnectError,ConnectionClosed,ConnectionError,ClientConnectionError)):
        return 503,"browser_disconnected","Browser or CDP connection was lost.",{}
    if isinstance(exc,CDPJSError):
        return 502,"browser_javascript_error","Browser JavaScript/CDP evaluation failed.",{}
    if isinstance(exc,ModelPickerUnavailable):
        extra={"stage":"model_picker"}
        if exc.reason: extra["reason"]=exc.reason
        if exc.helper_code: extra["helper_code"]=exc.helper_code
        if exc.reason=="timeout":
            return 504,"model_picker_timeout","Model Picker V2 did not complete before its deadline.",extra
        if exc.reason=="javascript_error":
            return 502,"model_picker_failed","Model Picker V2 returned a JavaScript or CDP error.",extra
        return 503,"model_picker_unavailable","The requested model picker or model selection could not be verified.",extra
    if isinstance(exc,ForegroundUnavailable):
        return 503,"foreground_unavailable","The owned browser tab could not be focused or verified.",{}
    if isinstance(exc,SendReadinessError):
        return 503,"send_readiness_error","Browser composer or send acknowledgment could not be verified.",{}
    if isinstance(exc,GenerationStuckError):
        return 504,"generation_stuck","Model generation stalled.",{"phase":exc.phase,"reason":exc.stall_kind,"stalled_for_seconds":exc.stalled_for}
    if isinstance(exc,(QueueDeadline,QueueTimeout)):
        return 503,"queue_timeout","Request queue deadline exceeded.",{"stage":"queue"}
    if isinstance(exc,Busy):
        return 503,"queue_full","Request queue capacity reached.",{"stage":"queue"}
    if isinstance(exc,LockAcquisitionError):
        return 503,"lock_timeout","Browser mutation lock could not be acquired.",{}
    if isinstance(exc,TimeoutError):
        return 504,"stage_timeout","Internal browser operation exceeded its deadline.",{"stage":exc.stage if isinstance(exc,StageDeadline) else stage}
    if isinstance(exc,ModeUnavailable):
        if "composer" in str(exc).lower():
            return 503,"page_not_ready","The editable page composer is not ready.",{}
        if stage=="model_picker":
            return 503,"model_picker_unavailable","The requested model selection could not be verified.",{}
        return 503,"model_or_privacy_unavailable","Requested model or privacy state could not be verified.",{}
    if isinstance(exc,CircuitOpenError):
        return 503,"circuit_open","Browser circuit is open; operator recovery may be required.",{"reason":exc.kind.value}
    if isinstance(exc,OwnedTabRequiredError):
        return 503,"owned_tab_required","Owned browser tab identity is unavailable or changed.",{}
    if isinstance(exc,BridgeError):
        extra={"reason":exc.reason}
        if exc.reason=="repair_guard" and trace.get("bridge_repair_guard_reason"):
            extra["repair_guard_reason"]=trace["bridge_repair_guard_reason"]
        cid=trace.get("bridge_failed_conversation_id")
        if isinstance(cid,str):
            extra.update(conversation_id=cid,response_completed=True)
        return 502,"invalid_model_json","Browser did not return valid protocol JSON.",extra
    if isinstance(exc,RuntimeError) and str(exc).startswith("Response ended without verified completion"):
        return 502,"response_incomplete","Browser response ended without verified completion.",{}
    if isinstance(exc,RuntimeError) and stage in ("navigation","recovery"):
        extra={}
        checks=getattr(exc,"navigation_failed_checks",None)
        if isinstance(checks,list):
            extra.update(reason="conversation_history_not_ready" if "history_visible" in checks else "conversation_readiness_failed",
                         failed_checks=checks,navigation_attempts=exc.navigation_attempts,conversation_id=exc.conversation_id)
        return 503,"page_not_ready","Browser page or requested conversation could not be verified.",extra
    return 500,"browser_error","Browser request failed unexpectedly.",{"reason":type(exc).__name__}

def error_response(exc):
    status,code,message,extra=classify(exc)
    if extra.get("submitted",state()[2]) is not False:
        message+=" Submission may already have occurred; do not automatically resend."
    else:
        message+=" No message was submitted."
    headers={"Retry-After":str(extra["retry_after"])} if "retry_after" in extra else {}
    return make_error(status,code,message,headers=headers,**extra)
