"""Opt-in, archive-first recovery of drafts in dedicated owned API tabs."""
import json
import hashlib
import math
import logging
import os
import stat
from pathlib import Path
from uuid import uuid4

from .dom_wait import wait_dom
from .selectors import selectors, visible_editor
from .spa_navigation import blank_predicate

logger = logging.getLogger(__name__)


def enabled():
    return os.getenv("W2A_AUTO_ARCHIVE_DRAFT") == "1"


def _plain_draft_probe(temporary, document=None):
    """Return a plain draft only on an idle, signed-in, fresh view."""
    editor = visible_editor(json.dumps(selectors()["composer"]["editor"] + ", " + selectors()["composer"]["fallback"]))
    mode = json.dumps(bool(temporary))
    same_doc = "" if document is None else f"||performance.timeOrigin!=={json.dumps(document)}"
    return (
        "()=>{const u=new URL(location.href);"
        f"if(u.origin!=='https://chatgpt.com'||u.pathname!=='/'||(u.searchParams.get('temporary-chat')==='true')!=={mode}{same_doc})return null;"
        "if(!document.querySelector('button[aria-label=\"Select ChatGPT model\"]')||"
        "document.querySelector('[data-turn-key],[data-message-author-role=user],[data-message-author-role=assistant],[data-testid=stop-button],#challenge-form,#cf-challenge-running,iframe[src*=\"challenges.cloudflare.com\"]'))return null;"
        f"const e={editor};"
        "if(!e||!e.isContentEditable||!e.closest('form')||e.matches(':disabled,[aria-disabled=true],[readonly]'))return null;"
        "if(e.querySelector('img,video,a,button,[contenteditable=false]')||![...e.querySelectorAll('*')].every(n=>['P','BR','SPAN','DIV'].includes(n.tagName)))return null;"
        "const f=e.closest('form');if([...f.querySelectorAll('input[type=file]')].some(n=>n.files?.length)||f.querySelector('[data-testid*=attachment],[data-testid*=file-preview]'))return null;"
        "const t=e.innerText;if(typeof t!=='string'||!t.trim()||t.length>4096)return null;"
        "if(!/[\\r\\n]/.test(t)&&t===e.textContent)return {text:t,document:performance.timeOrigin};"
        # Support only simple paragraph-only multiline drafts, not formatted HTML.
        "const nodes=[...e.childNodes];"
        "if(!nodes.length||!nodes.every(n=>n.nodeType===1&&n.tagName==='P'&&"
        "[...n.childNodes].every(c=>c.nodeType===3||(c.nodeType===1&&c.tagName==='BR'))))return null;"
        "const paragraphs=nodes.map(n=>n.innerText);"
        "const raw=e.textContent;"
        "return {text:t,document:performance.timeOrigin,paragraphs,raw};}"
    )


# A separate bounded contract for large and formatted text drafts. The
# archive is data, never rendered or executed. Do not recover actual uploads,
# embedded media, forms, active conversations or login/challenge screens.
MAX_EXTENDED_CHARS = 2_000_000
MAX_ARCHIVE_BYTES = 16 * 1024 * 1024

def extended_draft_probe(temporary, document=None):
    editor=visible_editor(json.dumps(selectors()["composer"]["editor"]+", "+selectors()["composer"]["fallback"]))
    same="" if document is None else "||performance.timeOrigin!=="+json.dumps(document)
    return (
        "()=>{const u=new URL(location.href);"
        f"if(u.origin!=='https://chatgpt.com'||u.pathname!=='/'||(u.searchParams.get('temporary-chat')==='true')!=={json.dumps(bool(temporary))}{same})return null;"
        "if(!document.querySelector('button[aria-label=\"Select ChatGPT model\"]')||"
        "document.querySelector('[data-turn-key],[data-message-author-role=user],[data-message-author-role=assistant],[data-testid=stop-button],#challenge-form,#cf-challenge-running,iframe[src*=\"challenges.cloudflare.com\"],button[data-testid=login-button]'))return null;"
        f"const e={editor};const f=e?.closest('form');"
        "if(!e||!f||!e.isContentEditable||e.closest('[inert]')||e.matches(':disabled,[aria-disabled=true],[readonly]'))return null;"
        "if([...f.querySelectorAll('input[type=file]')].some(n=>n.files?.length)||f.querySelector('[data-testid*=attachment],[data-testid*=file-preview]'))return null;"
        "if(e.querySelector('img,video,audio,iframe,object,embed,canvas,input,textarea,button,select,script,style,math,form,[data-testid*=attachment],[data-testid*=file-preview]'))return null;"
        "const allowed=new Set(['P','BR','SPAN','DIV','A','B','STRONG','I','EM','U','S','CODE','PRE','BLOCKQUOTE','UL','OL','LI','H1','H2','H3','H4','H5','H6','SVG','PATH','G','RECT','CIRCLE','LINE','POLYLINE','POLYGON','ELLIPSE','TITLE','DESC']);"
        "if(![...e.querySelectorAll('*')].every(n=>allowed.has(n.tagName.toUpperCase())))return null;"
        "const text=e.innerText,raw=e.textContent,html=e.innerHTML;"
        f"if(!raw.trim()||[text,raw,html].some(t=>typeof t!=='string'||t.length>{MAX_EXTENDED_CHARS}))return null;"
        "return {kind:'extended',text,raw,html,document:performance.timeOrigin};}"
    )

def draft_probe(temporary, document=None):
    return "()=>("+_plain_draft_probe(temporary,document)+")()||("+extended_draft_probe(temporary,document)+")()"

def archive_extended(snapshot, temporary, root=Path("/data/.draft-recovery")):
    """Durably preserve exact formatted draft, deduplicating identical content."""
    payload={"version":2,"temporary":bool(temporary),"text":snapshot["text"],
             "raw":snapshot["raw"],"html":snapshot["html"]}
    data=json.dumps(payload,ensure_ascii=False,separators=(",",":")).encode()
    if len(data)>MAX_ARCHIVE_BYTES:raise OSError("Draft archive size limit")
    root.mkdir(mode=0o700,exist_ok=True)
    st=root.lstat()
    if not stat.S_ISDIR(st.st_mode) or st.st_uid!=os.geteuid() or st.st_mode&0o077:
        raise OSError("Unsafe draft archive directory")
    name="extended-"+hashlib.sha256(data).hexdigest()+".json"
    path=root/name
    # Atomic publication after fsync. Concurrent writers cannot publish a
    # partial archive or overwrite an existing archive.
    tmp=root/(".draft-"+uuid4().hex)
    fd=os.open(tmp,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
    try:
        with os.fdopen(fd,"wb") as file:
            file.write(data);file.flush();os.fsync(file.fileno())
        try:os.link(tmp,path,follow_symlinks=False)
        except FileExistsError:
            fd2=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
            with os.fdopen(fd2,"rb") as file:
                st=os.fstat(file.fileno())
                if not stat.S_ISREG(st.st_mode) or st.st_uid!=os.geteuid() or st.st_mode&0o077 or st.st_size!=len(data) or file.read(len(data)+1)!=data:
                    raise OSError("Existing draft archive cannot be verified")
        dirfd=os.open(root,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
        try:os.fsync(dirfd)
        finally:os.close(dirfd)
    finally:
        tmp.unlink(missing_ok=True)
    return path

async def recover_extended_draft(driver,temporary,snapshot,identity_check):
    # Extended recovery is never allowed on the adopted login page.
    if identity_check is None or not driver.has_owned_target:return False
    identity_check()
    if not isinstance(snapshot,dict) or snapshot.get("kind")!="extended":return False
    doc=snapshot.get("document")
    if type(doc) not in (int,float) or not math.isfinite(doc):return False
    if any(not isinstance(snapshot.get(k),str) or len(snapshot[k])>MAX_EXTENDED_CHARS for k in ("text","raw","html")) or not snapshot["raw"].strip():
        return False
    # Focus is non-destructive; rich-link decorations can change on focus.
    # Archive both the original and the focused snapshot if they differ.
    archive_extended(snapshot,temporary)
    probe=extended_draft_probe(temporary,doc)
    editor=visible_editor(json.dumps(selectors()["composer"]["editor"]+", "+selectors()["composer"]["fallback"]))
    identity_check()
    focused=await driver._js_strict("(()=>{const p=("+probe+")();if(!p)return null;const e="+editor+";e.focus();return document.activeElement===e?("+probe+")():null;})()",timeout=8)
    identity_check()
    if not isinstance(focused,dict) or focused.get("document")!=doc or focused.get("raw")!=snapshot["raw"]:
        logger.warning("Extended draft recovery stopped: focus_snapshot")
        return False
    if any(not isinstance(focused.get(k),str) or len(focused[k])>MAX_EXTENDED_CHARS for k in ("text","raw","html")):return False
    if focused["html"]!=snapshot["html"] or focused["text"]!=snapshot["text"]:
        archive_extended(focused,temporary)
    expected=json.dumps({k:focused[k] for k in ("text","raw","html")},ensure_ascii=True)
    prefix=("const p=("+probe+")();const expected="+expected+
            ";if(!p||!Object.keys(expected).every(k=>p[k]===expected[k]))return 'snapshot_changed';const e="+editor+";")
    # Select and delete inside one browser task. No Send, no app-private
    # state, no replay after an uncertain deletion. A native edit command
    # dispatches the browser's normal editing events.
    operation=prefix+(
        "if(document.activeElement!==e)return 'focus_changed';"
        "const s=getSelection();if(!s)return 'selection_unavailable';"
        "const r=document.createRange();r.selectNodeContents(e);s.removeAllRanges();s.addRange(r);"
        "if(s.rangeCount!==1||s.isCollapsed)return 'selection_failed';"
        "const q=s.getRangeAt(0);"
        "if(q.startContainer!==e||q.startOffset!==0||q.endContainer!==e||q.endOffset!==e.childNodes.length)return 'selection_changed';"
        "if(!Object.keys(expected).every(k=>({text:e.innerText,raw:e.textContent,html:e.innerHTML})[k]===expected[k]))return 'snapshot_changed';"
        "return document.execCommand('delete',false,null)?'delete_dispatched':'delete_declined';")
    identity_check()
    result=await driver._js_strict("(()=>{"+operation+"})()",timeout=8)
    if result!="delete_dispatched":
        logger.warning("Extended draft recovery stopped: %s",result if result in ("snapshot_changed","focus_changed","selection_unavailable","selection_failed","selection_changed","delete_declined") else "unknown")
        return False
    if not await wait_dom(driver,blank_predicate(temporary,doc),5):
        logger.warning("Extended draft recovery stopped: blank_not_verified")
        return False
    identity_check()
    state=await inspect_fresh_or_draft(driver,temporary)
    identity_check()
    if not state or state.get("blank") is not True:return False
    logger.info("Archived extended draft and verified clean composer (chars=%d)",len(snapshot["raw"]))
    return True


def archive(text, temporary, root=Path("/data/.draft-recovery"), *, paragraphs=None):
    """Persist before mutation; never log content or overwrite an earlier draft."""
    root.mkdir(mode=0o700, exist_ok=True)
    s = root.lstat()
    if not stat.S_ISDIR(s.st_mode) or s.st_uid != os.getuid() or s.st_mode & 0o077:
        raise OSError("Unsafe draft archive directory")
    path = root / (uuid4().hex + ".json")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        payload = {"text": text, "temporary": bool(temporary)}
        if paragraphs is not None:
            payload["paragraphs"] = paragraphs
        json.dump(payload, f, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    dirfd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(dirfd)
    finally:
        os.close(dirfd)


_UNREAD = object()


async def inspect_fresh_or_draft(driver, temporary):
    """Inspect a clean blank page or the existing narrowly scoped draft contract.

    A blank fast path must not treat a file, rich editor content or a challenge
    as an empty composer. Return no account details or other conversation data.
    """
    editor = visible_editor(json.dumps(selectors()["composer"]["editor"] + ", " + selectors()["composer"]["fallback"]))
    blank = blank_predicate(temporary, None)
    expression = (
        "(()=>{const e="+editor+";const f=e?.closest('form');"
        "const signed=!!document.querySelector('button[aria-label=\"Select ChatGPT model\"]');"
        "const clean=!!e&&!!f&&!e.closest('[inert]')&&!e.querySelector('img,video,a,button,[contenteditable=false]')"
        "&&![...f.querySelectorAll('input[type=file]')].some(n=>n.files?.length)"
        "&&!f.querySelector('[data-testid*=attachment],[data-testid*=file-preview]');"
        "const noChallenge=!document.querySelector('#challenge-form,#cf-challenge-running,iframe[src*=\"challenges.cloudflare.com\"]');"
        "const ready=signed&&noChallenge&&clean&&("+blank+")();"
        "return {heap:performance.memory?.usedJSHeapSize??null,blank:ready,draft:ready?null:("+draft_probe(temporary)+")()};})()"
    )
    state = await driver._js_strict(expression, timeout=8)
    if not isinstance(state,dict) or type(state.get("blank")) is not bool:
        return None
    heap=state.pop("heap",None)
    if type(heap) in (int,float) and 0<=heap<2**53:
        driver._renderer_heap_estimate=int(heap)
    return state


async def recover_plain_draft(driver, temporary, *, snapshot=_UNREAD, identity_check=None):
    if not enabled():
        return False
    if snapshot is _UNREAD:
        snapshot = await driver._js_strict("(" + draft_probe(temporary) + ")()", timeout=3)
    if identity_check is not None:
        identity_check()
    if not isinstance(snapshot, dict):
        return False
    if snapshot.get("kind")=="extended":
        return await recover_extended_draft(driver,temporary,snapshot,identity_check)
    text, document = snapshot.get("text"), snapshot.get("document")
    if not isinstance(text, str) or not text.strip() or len(text) > 4096 or not isinstance(document, (int, float)):
        return False
    multiline = "\n" in text or "\r" in text
    paragraphs, raw = snapshot.get("paragraphs"), snapshot.get("raw")
    if multiline:
        if (not isinstance(paragraphs, list) or not paragraphs or
                not all(isinstance(part, str) for part in paragraphs) or
                sum(map(len, paragraphs)) > 4096 or
                not isinstance(raw, str) or len(raw) > 4096):
            return False
        archive(text, temporary, paragraphs=paragraphs)
    else:
        archive(text, temporary)
    probe = draft_probe(temporary, document)
    editor = visible_editor(json.dumps(selectors()["composer"]["editor"] + ", " + selectors()["composer"]["fallback"]))
    extra = ""
    if multiline:
        extra = ("||p.raw!==" + json.dumps(raw) +
                 "||JSON.stringify(p.paragraphs)!==JSON.stringify(" + json.dumps(paragraphs) + ")")
    exact = "const p=(" + probe + ")();if(!p||p.text!==" + json.dumps(text) + extra + ")return false;const e=" + editor + ";"
    if await driver._js_strict("(()=>{" + exact + "e.focus();return document.activeElement===e;})()", timeout=3) is not True:
        return False
    if identity_check is not None:
        identity_check()
    for kind in ("rawKeyDown", "keyUp"):
        if identity_check is not None:
            identity_check()
        response = await driver._cdp("Input.dispatchKeyEvent", {"type":kind,"key":"a","code":"KeyA","windowsVirtualKeyCode":65,"modifiers":2}, timeout=3, _retry=False)
        if "error" in response:
            return False
    selection = "return document.activeElement===e&&getSelection().toString()===p.text;"
    if multiline:
        # Browser selection can use different newline spacing between paragraphs.
        # Require the selection to stay inside the exact editor, include every
        # text character and match the archived visible text modulo newlines.
        selection = (
            "const s=getSelection();if(document.activeElement!==e||!s||s.rangeCount!==1||"
            "!e.contains(s.anchorNode)||!e.contains(s.focusNode)||s.isCollapsed)return false;"
            "const r=s.getRangeAt(0);"
            "return r.cloneContents().textContent===p.raw&&"
            "s.toString().replace(/[\\r\\n]/g,'')===p.text.replace(/[\\r\\n]/g,'');"
        )
    if await driver._js_strict("(()=>{" + exact + selection + "})()", timeout=3) is not True:
        return False
    if identity_check is not None:
        identity_check()
    for kind in ("rawKeyDown", "keyUp"):
        if identity_check is not None:
            identity_check()
        response = await driver._cdp("Input.dispatchKeyEvent", {"type":kind,"key":"Backspace","code":"Backspace","windowsVirtualKeyCode":8}, timeout=3, _retry=False)
        if "error" in response:
            return False
    if await wait_dom(driver, blank_predicate(temporary, document), 3):
        if identity_check is not None:
            identity_check()
        logger.info("Archived plain draft and verified empty fresh composer")
        return True
    return False


def readiness_flags_expression():
    editor=visible_editor(json.dumps(selectors()["composer"]["editor"]+", "+selectors()["composer"]["fallback"]))
    return ("(()=>{const e="+editor+";const f=e?.closest('form');"
        "return {home:location.origin==='https://chatgpt.com'&&location.pathname==='/',"
        "normal_mode:new URL(location.href).searchParams.get('temporary-chat')!=='true',"
        "signed:!!document.querySelector('button[aria-label=\"Select ChatGPT model\"]'),"
        "editor:!!e,editable:!!e&&(e.isContentEditable||e.tagName==='TEXTAREA'),form:!!f,"
        "empty:!!e&&!(e.value||e.textContent||'').trim(),"
        "enabled:!!e&&!e.matches(':disabled,[aria-disabled=true],[readonly]'),"
        "no_turns:!document.querySelector('[data-turn-key],[data-message-author-role=user],[data-message-author-role=assistant]'),"
        "idle:!document.querySelector('[data-testid=stop-button]'),"
        "no_rich:!!e&&!e.querySelector('img,video,a,button,[contenteditable=false]'),"
        "no_inert:!!e&&!e.closest('[inert]'),"
        "no_files:!!f&&![...f.querySelectorAll('input[type=file]')].some(n=>n.files?.length)&&!f.querySelector('[data-testid*=attachment],[data-testid*=file-preview]'),"
        "no_challenge:!document.querySelector('#challenge-form,#cf-challenge-running,iframe[src*=\"challenges.cloudflare.com\"]')}})()")
