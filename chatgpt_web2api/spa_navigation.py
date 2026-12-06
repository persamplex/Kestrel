"""Navigate through visible, public chat controls; fall back before sending."""
import json
import logging
import os
from pathlib import Path
import time
from .dom_wait import wait_dom
from .selectors import selectors, visible_editor

logger = logging.getLogger(__name__)
NEW_CHAT = """[...document.querySelectorAll('button,a')].find(e=>e.getClientRects().length&&(e.innerText.trim()==='New chat'||e.getAttribute('aria-label')==='New chat'))"""
TEMPORARY = """[...document.querySelectorAll('button')].find(e=>e.getClientRects().length&&['Temporary chat','Turn on temporary chat'].includes(e.getAttribute('aria-label')))"""

def blank_predicate(temporary, document):
    editor = visible_editor(json.dumps(selectors()["composer"]["editor"]+", "+selectors()["composer"]["fallback"]))
    document_check = "" if document is None else "||performance.timeOrigin!=="+json.dumps(document)
    return (
        "()=>{const u=new URL(location.href);"
        f"if(u.origin!=='https://chatgpt.com'||u.pathname!=='/'{document_check})return false;"
        f"if((u.searchParams.get('temporary-chat')==='true')!=={json.dumps(temporary)})return false;"
        f"const e={editor};"
        "return !!e && !e.matches(':disabled,[aria-disabled=true],[readonly]')"
        "&&(e.isContentEditable||e.tagName==='TEXTAREA')"
        "&&!(e.value||e.textContent||'').trim()"
        "&&!document.querySelector('[data-message-author-role=user],[data-message-author-role=assistant],[data-turn-key],[data-testid=stop-button]');}"
    )

def archived_draft():
    # Only an explicitly preserved, profile-specific plain-text draft.
    path=os.getenv("W2A_PRESERVED_DRAFT_FILE")
    if not path:return None
    try:
        p=Path(path)
        if p.parent!=Path("/data") or p.is_symlink() or p.stat().st_mode & 0o077:
            return None
        text=json.loads(p.read_text(encoding="utf-8"))["text"]
        return text if isinstance(text,str) and 0<len(text)<=512 and "\n" not in text else None
    except (OSError,ValueError,KeyError,TypeError):
        return None

def matching_draft_predicate(document,text):
    editor=visible_editor(json.dumps(selectors()["composer"]["editor"]+", "+selectors()["composer"]["fallback"]))
    return (
        "()=>{const u=new URL(location.href);"
        f"const e={editor};"
        f"if(u.origin!=='https://chatgpt.com'||u.pathname!=='/'||u.searchParams.get('temporary-chat')!=='true'||performance.timeOrigin!=={json.dumps(document)})return false;"
        "if(!e||!e.isContentEditable||!e.closest('form')||e.matches(':disabled,[aria-disabled=true],[readonly]'))return false;"
        "if(document.querySelector('[data-turn-key],[data-message-author-role=user],[data-message-author-role=assistant],[data-testid=stop-button]'))return false;"
        "if(e.querySelector('img,video,a,button,[contenteditable=false]')||![...e.querySelectorAll('*')].every(n=>['P','BR','SPAN','DIV'].includes(n.tagName)))return false;"
        "const f=e.closest('form');if([...f.querySelectorAll('input[type=file]')].some(n=>n.files?.length)||f.querySelector('[data-testid*=attachment],[data-testid*=file-preview]'))return false;"
        f"return e.innerText==={json.dumps(text)};}}"
    )

async def clear_preserved_temporary_draft(driver,document,text):
    if not text:return False
    pred=matching_draft_predicate(document,text)
    editor=visible_editor(json.dumps(selectors()["composer"]["editor"]+", "+selectors()["composer"]["fallback"]))
    if await driver._js_strict("("+pred+")()",timeout=3) is not True:
        return False
    if await driver._js_strict("(()=>{if(!("+pred+")())return false;const e="+editor+";e.focus();return document.activeElement===e;})()",timeout=3) is not True:
        return False
    for kind in ("rawKeyDown","keyUp"):
        r=await driver._cdp("Input.dispatchKeyEvent",{"type":kind,"key":"a","code":"KeyA","windowsVirtualKeyCode":65,"modifiers":2},timeout=3,_retry=False)
        if "error" in r:return False
    if await driver._js_strict("(()=>{if(!("+pred+")())return false;const e="+editor+";return document.activeElement===e&&getSelection().toString()==="+json.dumps(text)+";})()",timeout=3) is not True:
        return False
    for kind in ("rawKeyDown","keyUp"):
        r=await driver._cdp("Input.dispatchKeyEvent",{"type":kind,"key":"Backspace","code":"Backspace","windowsVirtualKeyCode":8},timeout=3,_retry=False)
        if "error" in r:return False
    if await wait_dom(driver,blank_predicate(True,document),2):
        logger.info("Archived draft restored by UI; cleared exact preserved text")
        return True
    return False

async def click(driver, selector):
    pos = await driver._js_strict(
        "(()=>{const e="+selector+";if(!e||e.matches(':disabled,[aria-disabled=true]'))return null;"
        "const r=e.getBoundingClientRect(),x=r.x+r.width/2,y=r.y+r.height/2;"
        "return e.contains(document.elementFromPoint(x,y))?{x,y}:null;})()",timeout=3)
    if not pos:
        return False
    for kind, buttons in (("mousePressed",1),("mouseReleased",0)):
        response=await driver._cdp("Input.dispatchMouseEvent",{
            "type":kind,**pos,"button":"left","buttons":buttons,"clickCount":1
        },timeout=3,_retry=False)
        if "error" in response:
            return False
    return True

async def navigate_fresh(driver, temporary):
    started=time.monotonic()
    try:
        # Never act on a challenge, login page, foreign origin or active generation.
        # Eligibility, document identity and desired blank state are read in
        # the same snapshot. No navigation or draft mutation occurs here.
        initial=await driver._js_strict(
            "(()=>{const eligible=location.origin==='https://chatgpt.com'"
            "&&!document.querySelector('[data-testid=stop-button],#challenge-form,#cf-challenge-running,iframe[src*=\"challenges.cloudflare.com\"]')"
            "&&!!document.querySelector('button[aria-label=\"Select ChatGPT model\"]');"
            "return {eligible,document:performance.timeOrigin,blank:eligible&&("
            +blank_predicate(temporary,None)+")()};})()",timeout=3)
        if not isinstance(initial,dict) or initial.get("eligible") is not True:
            return False
        doc=initial.get("document")
        if type(doc) not in (int,float):
            return False
        if initial.get("blank") is True:
            driver._current_conv_id=None
            logger.info("SPA fresh navigation reused verified blank document in %.3fs",time.monotonic()-started)
            return True
        normal=blank_predicate(False,doc)
        desired=blank_predicate(temporary,doc)
        # A normal home page can restore a saved draft. It is not send-ready,
        # but can be a valid intermediate page for the public Temporary toggle.
        # Never clear or submit that draft. Final temporary readiness remains strict.
        intermediate=(
            "()=>{const u=new URL(location.href);"
            f"return u.origin==='https://chatgpt.com'&&u.pathname==='/'&&performance.timeOrigin==={json.dumps(doc)}"
            "&&u.searchParams.get('temporary-chat')!=='true'"
            "&&!document.querySelector('[data-turn-key],[data-message-author-role=user],[data-message-author-role=assistant],[data-testid=stop-button]')"
            "&&!!("+TEMPORARY+");}"
        )
        transit=intermediate if temporary else normal
        saved=archived_draft() if temporary else None
        restored=matching_draft_predicate(doc,saved) if saved else None
        target_ready=desired if restored is None else "()=>("+desired+")()||("+restored+")()"
        if restored and await driver._js_strict("("+restored+")()",timeout=3) is True:
            if await clear_preserved_temporary_draft(driver,doc,saved):
                driver._current_conv_id=None
                logger.info("SPA fresh navigation ready in %.3fs",time.monotonic()-started)
                return True
            return False
        # Reuse an already empty verified view. A used temporary chat has turns
        # and cannot pass this predicate.
        if await driver._js_strict("("+desired+")()",timeout=3) is not True:
            if await driver._js_strict("("+transit+")()",timeout=3) is not True:
                if not await click(driver,NEW_CHAT):
                    return False
                # New chat may itself preserve temporary mode; accept only the
                # requested blank mode, or a confirmed normal blank view.
                if not await wait_dom(driver,"()=>("+transit+")()||("+target_ready+")()",3):
                    return False
            if temporary and await driver._js_strict("("+desired+")()",timeout=3) is not True:
                already_restored=restored is not None and await driver._js_strict("("+restored+")()",timeout=3) is True
                if not already_restored:
                    if not await click(driver,TEMPORARY):
                        return False
                    if not await wait_dom(driver,target_ready,3):
                        return False
                if restored and await driver._js_strict("("+restored+")()",timeout=3) is True:
                    if not await clear_preserved_temporary_draft(driver,doc,saved):
                        return False
        if await driver._js_strict("("+desired+")()",timeout=3) is not True:
            return False
        driver._current_conv_id=None
        logger.info("SPA fresh navigation ready in %.3fs",time.monotonic()-started)
        return True
    except Exception as exc:
        logger.info("SPA navigation unavailable (%s); full navigation fallback",type(exc).__name__)
        return False


# Use only the observed public, unscoped navigation controls. Select an
# enabled, hit-tested element in the same JS snapshot as its single click.
RECYCLE_NEW_CHAT = """(()=>{const u=new URL(location.href);
 if(u.origin!=='https://chatgpt.com'||document.querySelector('[data-testid=stop-button],#challenge-form,#cf-challenge-running,iframe[src*="challenges.cloudflare.com"]'))return 'unsafe';
 const candidates=[...document.querySelectorAll('button[aria-label="New chat"]'),
   ...[...document.querySelectorAll('button,a')].filter(e=>e.innerText.trim()==='New chat'),
   ...document.querySelectorAll('a[aria-label="Home"][href="/"]')];
 for(const e of candidates){
   if(!e.isConnected||e.matches(':disabled,[aria-disabled=true]')||e.closest('[inert]'))continue;
   const r=e.getBoundingClientRect();
   if(!r.width||!r.height||getComputedStyle(e).visibility!=='visible'||!e.contains(document.elementFromPoint(r.x+r.width/2,r.y+r.height/2)))continue;
   e.click(); return 'activated';
 }
 return 'unavailable';})()"""

async def navigate_recycle_home(driver,identity_check):
    """Single public navigation action; never submit or replay a message."""
    from .draft_recovery import draft_probe
    identity_check()
    reply=await driver._cdp("Runtime.evaluate",{"expression":RECYCLE_NEW_CHAT,
          "returnByValue":True,"awaitPromise":False,"timeout":3000},timeout=4,_retry=False)
    if "error" in reply or reply.get("result",{}).get("exceptionDetails"):
        raise RuntimeError("Recycle navigation outcome uncertain")
    action=reply.get("result",{}).get("result",{}).get("value")
    identity_check()
    if action not in ("activated","unavailable","unsafe"):
        raise RuntimeError("Recycle navigation outcome unknown")
    if action=="unsafe":
        raise RuntimeError("Recycle navigation refused unsafe state")
    if action=="unavailable":
        logger.info("Recycle SPA control unavailable")
        return False
    ready="()=>("+blank_predicate(False,None)+")()||!!("+draft_probe(False)+")()"
    if await wait_dom(driver,ready,timeout=8):
        identity_check()
        logger.info("Recycle SPA landing verified")
        return True
    identity_check()
    flags=await driver._js_strict("(()=>({home:location.origin==='https://chatgpt.com'&&location.pathname==='/',idle:!document.querySelector('[data-testid=stop-button]'),document_ready:document.readyState==='complete'}))()",timeout=3)
    if isinstance(flags,dict) and flags.get("home") is True and flags.get("idle") is True:
        if await wait_dom(driver,ready,timeout=3):
            identity_check()
            logger.info("Recycle SPA landing verified after hydration")
            return True
    identity_check()
    logger.info("Recycle SPA landing not verified: home=%s idle=%s",bool(isinstance(flags,dict) and flags.get("home")),bool(isinstance(flags,dict) and flags.get("idle")))
    return False
