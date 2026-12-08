"""Narrow, redacted contracts for installed Tampermonkey helpers."""
import asyncio
import json
import logging
import os
import re
import time
from .kestrel import active_trace, audit_event
from .dom_wait import wait_dom

logger = logging.getLogger(__name__)
MODELS = {"gpt-6.2", "gpt-6", "gpt-5.6"}
EFFORTS = {"instant": "none", "none": "none", "medium": "medium", "high": "high"}
SEND_CODES = frozenset("""BUSY EMPTY_MESSAGE INVALID_OPTION INTERRUPTED ABORTED CHAT_CHANGED
TIMEOUT MULTIPLE_EDITORS ATTACHMENT_DETECTED COMPOSER_CHANGED STATE_MISMATCH
EDITOR_LOST DRAFT_CHANGED FALLBACK_FAILED EDITOR_UNAVAILABLE DRAFT_EXISTS
FAST_INSERT_FAILED VERIFY_FAILED SEND_TIMEOUT FINAL_CHECK_FAILED
CHAT_CHANGED_AFTER_CLICK UNKNOWN_ERROR MULTIPLE_SEND_BUTTONS FOCUS_FAILED
SELECTION_FAILED""".split())
SEND_STAGES = frozenset("""initializing finding_editor checking_draft inserting verifying
waiting_for_send sending confirming completed""".split())
SEND_STATUSES = {"submission_indicated", "clicked_unconfirmed", "failed", "helper_not_ready", "draft_ready"}

def safe_code(value):
    # Error codes are machine enums, not error messages, prompts or raw logs.
    if isinstance(value, str) and re.fullmatch(r"[A-Z][A-Z_]{1,39}", value):
        return value
    return "UNKNOWN_ERROR"

def model_name(value):
    return value.lower().strip() if isinstance(value, str) and value.lower().strip() in MODELS else None

def effort_name(value):
    return EFFORTS.get(value.lower().strip()) if isinstance(value, str) else None

def send_report(value):
    if not isinstance(value, dict):
        return {"status": "unknown"}
    status = value.get("status")
    if status not in SEND_STATUSES:
        status = "failed" if value.get("success") is False else "unknown"
    out = {"status": status}
    if value.get("success") is False or value.get("code"):
        out["helper_code"] = safe_code(value.get("code"))
    if value.get("stage") in SEND_STAGES:
        out["helper_stage"] = value["stage"]
    for key in ("success", "sent", "verified"):
        if key in value and (value[key] is None or type(value[key]) is bool):
            out[key] = value[key]
    if value.get("method") in ("existing-draft", "chunked-insert", "dom-mutation", "fast-dom"):
        out["method"] = value["method"]
    for key in ("mutationMs", "insertMs", "clickMs", "elapsedMs", "characters", "inputGuardDraftMs"):
        if type(value.get(key)) in (int, float) and 0 <= value[key] <= 10**8:
            out[key] = value[key]
    if type(value.get("inputGuardMatched")) is bool:
        out["inputGuardMatched"]=value["inputGuardMatched"]
    for key in ("literalComposer","literalDraftVerified","literalPastePrevented","literalInsertAccepted",
                "literalSameEditor","literalCodePresent","literalTextExact","literalVisible","literalFocused"):
        if type(value.get(key)) is bool:
            out[key]=value[key]
    if value.get("literalPhase") in ("initial","seed","insert","helper_verify","send"):
        out["literalPhase"]=value["literalPhase"]
    for key in ("literalEditorCount","literalTextChars","literalPasteMs","literalInsertMs"):
        if type(value.get(key)) in (int,float) and 0<=value[key]<=10**8:
            out[key]=value[key]
    if value.get("version") == "8.0.0":
        out["version"] = "8.0.0"
    return out

# New console contract: getter takes no arguments; setter takes effort only.
# Do not select or switch a language model here.
EFFORT_COMMANDS = {"none": "None", "medium": "Medium", "high": "High"}

def _helper_duration(value):
    return round(value, 3) if type(value) in (int, float) and 0 <= value <= 10**8 else None

async def set_console_model(driver, model, effort):
    from .model_modes import ModelPickerUnavailable
    from .cdp_driver import CDPReconnectError
    model = model_name(model)
    effort = effort_name(effort)
    if not model or not effort:
        raise ValueError("Invalid console model or effort")
    request_id = (active_trace.get() or {}).get("id")
    started = time.monotonic()
    report = {"model": model, "effort": effort, "status": "unknown"}
    try:
        readiness_started = time.monotonic()
        if not await wait_dom(driver, "()=>location.origin==='https://chatgpt.com'&&typeof window.getChatGPTModel==='function'&&typeof window.setChatGPTModel==='function'", timeout=3):
            report.update(status="unavailable", helper_code="HELPER_NOT_READY")
            raise ModelPickerUnavailable("Effort helper unavailable", reason="helper_unavailable", helper_code="HELPER_NOT_READY")
        report["readiness_ms"] = round((time.monotonic()-readiness_started)*1000,3)
        target, socket = driver.target_id, driver._ws
        lease=getattr(driver,"_foreground_lease",None)
        cache_enabled=(os.getenv("KESTREL_EFFORT_CACHE","1")=="1"
                       and getattr(driver,"has_owned_target",False) is True
                       and lease is not None and getattr(lease,"released",True) is False)
        cache_token=""
        if cache_enabled:
            # A new target or transport cannot inherit a prior proof.
            import secrets
            prior=getattr(driver,"_effort_cache_token",None)
            if not isinstance(prior,tuple) or len(prior)!=3 or prior[0]!=target or prior[1] is not socket:
                prior=(target,socket,secrets.token_hex(16))
                driver._effort_cache_token=prior
            cache_token=prior[2]
        # One CDP transaction, no transport replay. Getter is authoritative;
        # setter is only needed on a mismatch. No second getter after a
        # successful setter that already reports its verified current state.
        expression = """(async()=>{
const path=location.pathname,doc=performance.timeOrigin;
const samePage=()=>location.origin==='https://chatgpt.com'&&location.pathname===path&&performance.timeOrigin===doc;
if(!samePage()||typeof window.getChatGPTModel!=='function'||typeof window.setChatGPTModel!=='function')
  return {success:false,code:'HELPER_NOT_READY'};
const targetModel=%s,targetEffort=%s,guardEnabled=%s,cacheEnabled=%s,cacheToken=%s;
const guardStart=performance.now();
// The public closed picker shows the effort (e.g. High), not the model
// family. Reuse only a prior full verification of this exact document,
// route, picker node and transport. A changed picker invalidates the proof.
const cacheKey='__kestrelVerifiedEffortV1';
const picker=()=>{
 if(!cacheEnabled||!samePage()||!document.hasFocus())return null;
 const bs=[...document.querySelectorAll('button[aria-label="Select ChatGPT model"]')].filter(e=>
 e.isConnected&&e.getClientRects().length&&getComputedStyle(e).visibility==='visible'&&
 !e.closest('[inert],[aria-hidden=true]')&&!e.matches(':disabled,[aria-disabled=true]'));
 if(bs.length!==1||bs[0].getAttribute('aria-expanded')!=='false')return null;
 const label=(bs[0].innerText||'').trim().toLowerCase();
 return ['high','medium','instant','none'].includes(label)?{node:bs[0],label:label==='instant'?'none':label}:null;
};
const clearProof=()=>{const p=window[cacheKey];try{p?.observer?.disconnect();}catch{}delete window[cacheKey];};
if(cacheEnabled){
 try{
 const p=window[cacheKey],q=picker();
 if(p&&q&&p.token===cacheToken&&p.doc===doc&&p.path===path&&p.node===q.node&&
    p.model===targetModel&&p.effort===targetEffort&&q.label===targetEffort&&
    !p.invalid&&!p.observer.takeRecords().length)
  return {success:true,model:targetModel,effort:targetEffort,operation:'dom_cached',
          samePage:true,cacheVerified:true,durationMs:performance.now()-guardStart,under500ms:true};
 clearProof();
 }catch{clearProof();}
}
const remember=(r)=>{
 if(!cacheEnabled||!samePage()||r?.success!==true||r?.hasError||r?.cleanupWarning||
    r?.model!==targetModel||r?.effort!==targetEffort)return;
 try{
 const q=picker();if(!q||q.label!==targetEffort)return;
 clearProof();
 const p={token:cacheToken,doc,path,node:q.node,model:targetModel,effort:targetEffort,invalid:false};
 p.observer=new MutationObserver(()=>{p.invalid=true;p.observer.disconnect();});
 p.observer.observe(q.node,{attributes:true,childList:true,characterData:true,subtree:true});
 window[cacheKey]=p;
 }catch{clearProof();}
};
const norm=v=>typeof v==='string'?v.trim().toLowerCase():null;
const normEffort=v=>norm(v)==='instant'?'none':norm(v);
const safeError=v=>typeof v==='string'&&/^[A-Z][A-Z_]{1,39}$/.test(v)?v:null;
const pack=r=>({success:r?.success===true,model:norm(r?.model),effort:normEffort(r?.effort),
 durationMs:typeof r?.durationMs==='number'?r.durationMs:null,
 under500ms:typeof r?.under500ms==='boolean'?r.under500ms:null,
 code:safeError(r?.code)||safeError(r?.error),hasError:!!r?.error,
 cleanupWarning:!!r?.cleanupWarning});
let t=performance.now(),g;
try{g=pack(await window.getChatGPTModel());}catch(e){g={success:false,code:'GETTER_EXCEPTION',hasError:true};}
const getterMs=performance.now()-t;
const result=(r,operation,extra={})=>{
 if(g?.success===true&&g.model===targetModel&&!g.cleanupWarning&&
    (!extra.guardOutcome||['already_applied','retry_verified'].includes(extra.guardOutcome)))remember(r);
 return {...r,operation,getter:g,getterMs,samePage:samePage(),...extra};
};
if(!samePage())return result({success:false,code:'PAGE_CHANGED'},'get');
if(!g.success||g.cleanupWarning)return result({...g,success:false,code:g.code||'GETTER_FAILED'},'get');
if(g.model!==targetModel)return result({...g,success:false,code:'MODEL_MISMATCH'},'get');
if(g.effort===targetEffort)return result(g,'get');
if(!['none','medium','high'].includes(g.effort))
 return result({...g,success:false,code:'EFFORT_UNVERIFIED'},'get');
t=performance.now();
let s;
try{s=pack(await window.setChatGPTModel(%s));}catch(e){s={success:false,code:'SETTER_EXCEPTION',hasError:true};}
const setterMs=performance.now()-t;
const initial={setter:s,setterMs};
const finish=(r,extra={})=>result(r,'set',{...initial,...extra});
if(!guardEnabled||s.success||s.code!=='TIMEOUT'||s.cleanupWarning||!samePage())
 return finish(s);
// Only a completed helper TIMEOUT is eligible. A CDP timeout, exception,
// unknown operation or cleanup warning must not cause another mutation.
const ready=()=>{
 if(!samePage()||!document.hasFocus()||typeof window.getChatGPTModel!=='function'||typeof window.setChatGPTModel!=='function')return false;
 const visible=e=>e.getClientRects().length>0&&getComputedStyle(e).visibility==='visible';
 const editors=[...document.querySelectorAll('#prompt-textarea,[contenteditable=true][role=textbox],textarea#prompt-textarea')].filter(visible);
 return editors.length===1&&(editors[0].isContentEditable||editors[0].tagName==='TEXTAREA')&&
 !editors[0].matches(':disabled,[readonly],[aria-disabled=true]')&&
 !document.querySelector('[data-testid=stop-button],#challenge-form,#cf-challenge-running,[id^=cf-chl-],iframe[src*="challenges.cloudflare.com"]')&&
 ![...document.querySelectorAll('a[href*="/auth/login"],button[data-testid=login-button]')].some(visible);
};
const rejected=(reason,extra={})=>finish({...s,success:false},{guardOutcome:reason,...extra});
if(!ready()||performance.now()-guardStart>7000)return rejected('not_ready');
t=performance.now();
let check;
try{check=pack(await window.getChatGPTModel());}catch(e){check={success:false,code:'GETTER_EXCEPTION',hasError:true};}
const checkMs=performance.now()-t;
const checked={recoveryGetter:check,recoveryGetterMs:checkMs};
if(!samePage()||!check.success||check.hasError||check.cleanupWarning||check.model!==targetModel||
 !['none','medium','high'].includes(check.effort))return rejected('recheck_failed',checked);
if(check.effort===targetEffort)return ready()?finish(check,{...checked,guardOutcome:'already_applied'}):rejected('not_ready',checked);
if(!ready()||performance.now()-guardStart>7000)return rejected('not_ready',checked);
t=performance.now();
let retry;
try{retry=pack(await window.setChatGPTModel(%s));}catch(e){retry={success:false,code:'SETTER_EXCEPTION',hasError:true};}
return finish(retry,{...checked,retrySetter:retry,retrySetterMs:performance.now()-t,
 guardOutcome:retry.success&&ready()&&!retry.hasError&&!retry.cleanupWarning&&retry.model===targetModel&&retry.effort===targetEffort?'retry_verified':'retry_failed'});
})()""" % (json.dumps(model), json.dumps(effort),
               json.dumps(os.getenv("KESTREL_EFFORT_GUARD","1")=="1"),
               json.dumps(cache_enabled),json.dumps(cache_token),
               json.dumps(EFFORT_COMMANDS[effort]),json.dumps(EFFORT_COMMANDS[effort]))
        helper_started = time.monotonic()
        reply = await driver._cdp("Runtime.evaluate", {"expression": expression, "awaitPromise": True, "returnByValue": True, "timeout": 11000}, timeout=11.5, _retry=False)
        report["helper_ms"] = round((time.monotonic()-helper_started)*1000,3)
        if "error" in reply or reply.get("result", {}).get("exceptionDetails"):
            report.update(status="javascript_error", helper_code="CDP_ERROR" if "error" in reply else "JAVASCRIPT_EXCEPTION")
            raise ModelPickerUnavailable("Effort helper evaluation failed", reason="javascript_error", helper_code=report["helper_code"])
        value = reply.get("result", {}).get("result", {}).get("value")
        if not isinstance(value, dict):
            report.update(status="invalid_result", helper_code="INVALID_RESULT")
            raise ModelPickerUnavailable("Effort helper returned invalid result", reason="invalid_result", helper_code="INVALID_RESULT")
        if driver.target_id != target or driver._ws is not socket:
            report.update(status="verification_failed",helper_code="TARGET_CHANGED")
            raise ModelPickerUnavailable("Effort helper target changed",reason="verification_failed",helper_code="TARGET_CHANGED")
        operation = value.get("operation")
        getter = value.get("getter") if isinstance(value.get("getter"), dict) else {}
        report.update(observed_model=model_name(value.get("model")), observed_effort=effort_name(value.get("effort")),
                      operation=operation if operation in ("get","set","dom_cached") else None,
                      cleanup_warning=value.get("cleanupWarning") is True,
                      fast_probe=operation=="get" and value.get("success") is True)
        if operation=="dom_cached":
            if (not cache_enabled or value.get("cacheVerified") is not True or
                value.get("success") is not True or value.get("samePage") is not True or
                report["observed_model"]!=model or report["observed_effort"]!=effort):
                report.update(status="verification_failed",helper_code="VERIFICATION_FAILED")
                raise ModelPickerUnavailable("Cached effort proof not verified",reason="verification_failed",helper_code="VERIFICATION_FAILED")
            report.update(status="verified",fast_probe=True,cache_verified=True,
                          duration_ms=_helper_duration(value.get("durationMs")))
            return
        outcome = value.get("guardOutcome")
        if outcome in ("not_ready","recheck_failed","already_applied","retry_verified","retry_failed"):
            report["effort_guard"]=outcome
        for stage,label in (("getter","getter"),("setter","setter"),("recoveryGetter","recovery_getter"),("retrySetter","retry_setter")):
            part = value.get(stage)
            if isinstance(part, dict):
                report[label+"_duration_ms"] = _helper_duration(part.get("durationMs"))
                report[label+"_under500ms"] = part.get("under500ms") if type(part.get("under500ms")) is bool else None
                report[label+"_error_present"] = part.get("hasError") is True
                report[label+"_error_code"] = safe_code(part["code"]) if part.get("code") else None
                report[label+"_wall_ms"] = _helper_duration(value.get(stage+"Ms"))
        duration = _helper_duration(value.get("durationMs"))
        report["duration_ms"] = duration
        report["under500ms"] = (duration < 500 and value.get("under500ms") is True) if duration is not None else None
        if value.get("success") is not True:
            code = safe_code(value.get("code"))
            report.update(status="failed", helper_code=code)
            raise ModelPickerUnavailable("Effort helper rejected selection", reason="helper_failed", helper_code=code)
        if outcome is not None:
            initial=value.get("setter")
            check=value.get("recoveryGetter")
            retry=value.get("retrySetter")
            def verified(part, expected=None):
                return (isinstance(part,dict) and part.get("success") is True
                        and not part.get("hasError") and not part.get("cleanupWarning")
                        and model_name(part.get("model"))==model
                        and effort_name(part.get("effort")) in EFFORTS.values()
                        and (expected is None or effort_name(part.get("effort"))==expected))
            recovered=(os.getenv("KESTREL_EFFORT_GUARD","1")=="1"
                       and operation=="set" and isinstance(initial,dict)
                       and initial.get("success") is False and initial.get("code")=="TIMEOUT"
                       and not initial.get("cleanupWarning") and verified(check)
                       and ((outcome=="already_applied" and verified(check,effort) and retry is None)
                            or (outcome=="retry_verified" and effort_name(check.get("effort"))!=effort
                                and verified(retry,effort))))
            if not recovered:
                report.update(status="verification_failed",helper_code="VERIFICATION_FAILED")
                raise ModelPickerUnavailable("Effort recovery not verified",reason="verification_failed",helper_code="VERIFICATION_FAILED")
        if (operation not in ("get","set") or getter.get("success") is not True or
                model_name(getter.get("model")) != model or getter.get("cleanupWarning") is True or
                value.get("samePage") is not True or report["cleanup_warning"] or
                report["observed_model"] != model or report["observed_effort"] != effort):
            report.update(status="verification_failed", helper_code="VERIFICATION_FAILED")
            raise ModelPickerUnavailable("Effort or unchanged model not verified", reason="verification_failed", helper_code="VERIFICATION_FAILED")
        report["status"] = "verified"
    except asyncio.CancelledError:
        report.update(status="cancelled",helper_code="CANCELLED")
        raise
    except TimeoutError:
        report.update(status="timeout",helper_code="TIMEOUT")
        raise ModelPickerUnavailable("Effort helper timed out", reason="timeout", helper_code="TIMEOUT") from None
    except ModelPickerUnavailable:
        raise
    except Exception as exc:
        report.update(status="transport_error",helper_code="TRANSPORT_ERROR")
        if not driver.is_connected or driver._should_reconnect(exc):
            raise CDPReconnectError("Browser disconnected during effort selection") from None
        raise ModelPickerUnavailable("Effort helper evaluation failed", reason="transport_error", helper_code="TRANSPORT_ERROR") from None
    finally:
        report["elapsed_ms"] = round((time.monotonic()-started)*1000,3)
        report["end_to_end_under500ms"] = report["elapsed_ms"] < 500
        (logger.info if report["status"]=="verified" else logger.warning)(
            "MODEL_PICKER request_id=%s target=%s %s", request_id, driver.target_id, json.dumps(report,separators=(",",":")))
        audit_event("model_picker", **report)
