"""Read a disabled Send control's actual tooltip. Never click or enable it."""
import asyncio
import re
import time

# Only a unique visible disabled Send button belonging to the live composer.
BUTTON = """(()=>{const es=[...document.querySelectorAll('[contenteditable=true][role=textbox],textarea#prompt-textarea,#prompt-textarea,input[placeholder="Ask ChatGPT"]')].filter(e=>e.getClientRects().length&&getComputedStyle(e).visibility==='visible'&&!e.closest('[inert]'));
if(es.length!==1||location.origin!=='https://chatgpt.com'||!document.hasFocus())return null;
const f=es[0].closest('form');if(!f)return null;
const bs=[...f.querySelectorAll('button[data-testid="send-button"],button[data-testid="composer-submit-button"],button[aria-label="Send message" i],button[aria-label="Send prompt" i],button[aria-label="Send" i]')].filter(b=>b.getClientRects().length&&getComputedStyle(b).visibility==='visible');
if(bs.length!==1)return null;const b=bs[0];
return b.matches(':disabled,[aria-disabled=true]')?b:null;})()"""

# Fixed phrases only. Generic disabled controls, empty drafts, upgrade offers
# and unrelated text in conversation history are not evidence of rate limits.
_LIMIT = re.compile(
    r"\b(?:too many requests|rate[- ]limited|rate[- ]limit (?:exceeded|reached|hit)|(?:reached|hit|exceeded) (?:your |the )?rate[- ]limit|"
    r"(?:message|usage|request) limit (?:reached|exceeded|hit)|"
    r"(?:reached|hit|exceeded) (?:your |the |a )?(?:[a-z0-9.+-]+ ){0,7}(?:message|usage|request) limit|"
    r"you(?:'ve| have) (?:reached|hit) (?:your|the) limit\b|"
    r"(?:reached|hit|exceeded) (?:the |your )?maximum number of messages|"
    r"(?:you(?:'ve| have) )?(?:used|sent) (?:all|the maximum number of) (?:your )?(?:[a-z0-9.+-]+ ){0,5}messages)\b",
    re.I,
)


def limit_text(value):
    return isinstance(value,str) and bool(_LIMIT.search(value.replace("’","'")[:1000]))


def retry_delay(text):
    """Explicit relative wait only; do not guess an account reset time."""
    text=text.lower()
    m=re.search(r"\b(?:try again|retry|wait|resets?|available again)(?:\s+(?:in|for|after))?\s+(\d{1,6})\s*(seconds?|secs?|minutes?|mins?|hours?|hrs?|days?)\b",text)
    if m:
        unit=m.group(2)
        return max(1,int(m.group(1))* (86400 if unit.startswith("day") else 3600 if unit.startswith(("hour","hr")) else 60 if unit.startswith(("min",)) else 1)),False
    return 60,True


def snapshot_expression():
    return """(()=>{const b="""+BUTTON+""";if(!b)return null;
const nodes=[b];for(let p=b.parentElement,i=0;p&&i<3&&p.tagName!=='FORM';p=p.parentElement,i++)nodes.push(p);
const visible=e=>!!e?.getClientRects().length&&getComputedStyle(e).visibility==='visible';
const texts=[];const add=v=>{if(typeof v==='string'&&v.trim())texts.push(v.slice(0,1000));};
for(const n of nodes){for(const k of ['title','aria-label','aria-description','data-tooltip-content','data-tooltip'])add(n.getAttribute(k));
for(const id of (n.getAttribute('aria-describedby')||'').split(/\\s+/).slice(0,8)){if(!id)continue;const t=document.getElementById(id);if(t)add(t.innerText||t.textContent);}}
const tips=[...document.querySelectorAll('[role=tooltip]')].filter(visible).slice(0,8).map(e=>(e.innerText||e.textContent||'').slice(0,1000));
const r=b.getBoundingClientRect(),x=r.x+r.width/2,y=r.y+r.height/2;
const hit=document.elementFromPoint(x,y);const hoverable=!!hit&&(b.contains(hit)||nodes.includes(hit)||nodes.slice(1).some(n=>n.contains(hit)&&n.getBoundingClientRect().width<=r.width+40));
return {doc:performance.timeOrigin,path:location.href,disabled:true,linked:texts.slice(0,24),tips,x,y,hoverable};})()"""


async def detect(driver,lease,*,allow_hover=True):
    """Bounded owned-tab check. Return no raw UI text; no submission.

    A newly visible tooltip after hovering the exact disabled Send control
    is eligible, as is text directly linked to that control. Existing
    unrelated tooltips are ignored. Any target/document drift fails closed.
    """
    if lease is None or not getattr(driver,"has_owned_target",False):
        return None
    target,socket=driver.target_id,driver._ws
    def same():
        lease.assert_identity()
        return driver.target_id==target and driver._ws is socket and driver.is_connected
    try:
        if not same():return None
        before=await driver._js_strict(snapshot_expression(),timeout=2)
        if not isinstance(before,dict) or before.get("disabled") is not True or not same():return None
        def match(values,source):
            if not isinstance(values,list):return None
            for value in values:
                if limit_text(value):
                    seconds,estimated=retry_delay(value)
                    return {"source":source,"retry_after":seconds,"retry_after_estimated":estimated}
            return None
        found=match(before.get("linked"),"send_button_description")
        if found:return found
        if not allow_hover or before.get("hoverable") is not True:return None
        x,y=before.get("x"),before.get("y")
        if type(x) not in (int,float) or type(y) not in (int,float) or not 0<=x<100000 or not 0<=y<100000:return None
        # A normal hover only, never mousePressed, keyboard, JS click, or
        # a change to the disabled attribute. The page chooses its tooltip.
        reply=await driver._cdp("Input.dispatchMouseEvent",{"type":"mouseMoved","x":x,"y":y,"button":"none","buttons":0},timeout=2,_retry=False)
        if "error" in reply:return None
        deadline=time.monotonic()+1.6
        old_tips=before.get("tips") if isinstance(before.get("tips"),list) else []
        while time.monotonic()<deadline:
            await asyncio.sleep(.2)
            if not same():return None
            now=await driver._js_strict(snapshot_expression(),timeout=max(.1,min(1,deadline-time.monotonic())))
            if not isinstance(now,dict) or now.get("disabled") is not True or not same():return None
            if now.get("doc")!=before.get("doc") or now.get("path")!=before.get("path"):return None
            found=match(now.get("linked"),"send_button_description")
            if found:return found
            tips=now.get("tips")
            if isinstance(tips,list):
                found=match([t for t in tips if t not in old_tips],"send_button_tooltip")
                if found:return found
    except Exception:
        # A failed observation is not evidence of a quota restriction.
        return None
    return None
