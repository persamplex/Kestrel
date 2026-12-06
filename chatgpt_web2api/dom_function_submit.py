"""Standard DOM button activation. No private framework or network hooks."""
import json
import os
import time
import logging

logger=logging.getLogger(__name__)
from .selectors import visible_editor

def expression(locator_data):
    editor=visible_editor("__D.editor")
    return """(__D=>{const editor="""+editor+""";
      if(location.origin!=='https://chatgpt.com'||!editor||document.querySelector('#challenge-form,#cf-challenge-running,iframe[src*=\"challenges.cloudflare.com\"],button[data-testid=login-button]')||
         document.visibilityState!=='visible'||!document.hasFocus()||
         !editor.isConnected||editor.closest('[inert]')||
         !(editor.isContentEditable||editor.tagName==='TEXTAREA'))return 'unsupported';
      const form=editor.closest('form');
      if(!form||document.querySelector('[data-testid=stop-button]'))return 'unsupported';
      if(!(editor.value||editor.textContent||'').trim())return 'unsupported';
      if(editor.matches(':disabled,[aria-disabled=true],[readonly]'))return 'unsupported';
      const groups=[()=>document.querySelectorAll(__D.testId),()=>form.querySelectorAll(__D.label),()=>form.querySelectorAll(__D.submit)];
      for(const getGroup of groups){
        const group=getGroup();
        for(const b of group){
          if(!(b instanceof HTMLButtonElement)||!b.isConnected||(!form.contains(b)&&b.form!==form))continue;
          if(b.matches(':disabled,[aria-disabled=true],[data-testid=stop-button]')||b.closest('[inert]'))continue;
          const r=b.getBoundingClientRect();
          if(!r.width||!r.height||!b.contains(document.elementFromPoint(r.x+r.width/2,r.y+r.height/2)))continue;
          b.click();
          return 'activated';
        }
      }
      return 'unsupported';
    })("""+json.dumps(locator_data)+")"

def timed_expression(locator_data):
    code=expression(locator_data)
    # All measurements describe our own public UI action. No application state
    # or private function argument is inspected.
    code=code.replace("b.click();","__ready=performance.now(); b.click(); __clicked=performance.now();",1)
    return ("/*w2a-v10-timing*/(()=>{const __start=performance.now();"
            "let __ready=null,__clicked=null;const status="+code+
            ";const __end=performance.now();return {status,timing:{"
            "wall_start_ms:performance.timeOrigin+__start,"
            "wall_end_ms:performance.timeOrigin+__end,"
            "js_ms:__end-__start,check_ms:__ready===null?null:__ready-__start,"
            "click_ms:__clicked===null?null:__clicked-__ready}};})()")

async def activate_if_supported(driver,locator_data):
    from .cdp_driver import SendReadinessError
    from .kestrel import active_trace, record_numeric_phase
    profiling=os.getenv("W2A_TIMING_PROFILE","0")=="1"
    timed=profiling or active_trace.get() is not None
    expr=timed_expression(locator_data) if timed else expression(locator_data)
    wall_start=time.time_ns()/1e6
    mono_start=time.monotonic_ns()/1e6
    response=await driver._cdp("Runtime.evaluate",{
        "expression":expr,"returnByValue":True,
        "awaitPromise":False,"timeout":5000
    },timeout=6,_retry=False)
    elapsed=time.monotonic_ns()/1e6-mono_start
    wall_end=time.time_ns()/1e6
    result=response.get("result",{})
    if "error" in response or result.get("exceptionDetails"):
        raise SendReadinessError("DOM function activation outcome uncertain")
    value=result.get("result",{}).get("value")
    record_numeric_phase("send_dom_roundtrip_ms",elapsed)
    if timed and isinstance(value,dict):
        timing=value.get("timing",{})
        try:
            before=float(timing["wall_start_ms"])-wall_start
            after=wall_end-float(timing["wall_end_ms"])
            js=float(timing["js_ms"])
            valid=(before>=-5 and after>=-5 and js>=0 and abs(before+after+js-elapsed)<10)
            record_numeric_phase("send_dom_js_ms",js)
            record_numeric_phase("send_dom_check_ms",timing["check_ms"])
            record_numeric_phase("send_dom_click_ms",timing["click_ms"])
            record_numeric_phase("send_dom_outside_js_ms",max(0,elapsed-js))
            if valid:
                record_numeric_phase("send_dom_before_js_ms",max(0,before))
                record_numeric_phase("send_dom_after_js_ms",max(0,after))
            if profiling:
                logger.info("V12 DOM timing %s",json.dumps({
                    "roundtrip_ms":round(elapsed,3),"js_ms":round(js,3),
                    "check_ms":timing["check_ms"],"click_ms":timing["click_ms"],
                    "before_js_ms":round(before,3) if valid else None,
                    "after_js_ms":round(after,3) if valid else None,"wall_clock_valid":valid
                }))
        except (ValueError,TypeError,KeyError):
            logger.warning("V10 timing unavailable")
        value=value.get("status")
    if value=="activated":return True
    if value=="unsupported":return False
    raise SendReadinessError("DOM function activation outcome unknown")
