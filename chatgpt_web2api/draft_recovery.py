"""Opt-in recovery of plain-text drafts in a dedicated API browser profile."""
import json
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


def draft_probe(temporary, document=None):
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
    state = await driver._js_strict(expression, timeout=3)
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
