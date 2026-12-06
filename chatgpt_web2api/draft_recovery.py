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
        "const t=e.innerText;return typeof t==='string'&&t.trim()&&t.length<=4096&&!/[\\r\\n]/.test(t)&&t===e.textContent?{text:t,document:performance.timeOrigin}:null;}"
    )


def archive(text, temporary, root=Path("/data/.draft-recovery")):
    """Persist before mutation; never log content or overwrite an earlier draft."""
    root.mkdir(mode=0o700, exist_ok=True)
    s = root.lstat()
    if not stat.S_ISDIR(s.st_mode) or s.st_uid != os.getuid() or s.st_mode & 0o077:
        raise OSError("Unsafe draft archive directory")
    path = root / (uuid4().hex + ".json")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump({"text": text, "temporary": bool(temporary)}, f, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    dirfd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(dirfd)
    finally:
        os.close(dirfd)


async def recover_plain_draft(driver, temporary):
    if not enabled():
        return False
    snapshot = await driver._js_strict("(" + draft_probe(temporary) + ")()", timeout=3)
    if not isinstance(snapshot, dict):
        return False
    text, document = snapshot.get("text"), snapshot.get("document")
    if not isinstance(text, str) or not text.strip() or len(text) > 4096 or "\n" in text or "\r" in text or not isinstance(document, (int, float)):
        return False
    archive(text, temporary)
    probe = draft_probe(temporary, document)
    editor = visible_editor(json.dumps(selectors()["composer"]["editor"] + ", " + selectors()["composer"]["fallback"]))
    exact = "const p=(" + probe + ")();if(!p||p.text!==" + json.dumps(text) + ")return false;const e=" + editor + ";"
    if await driver._js_strict("(()=>{" + exact + "e.focus();return document.activeElement===e;})()", timeout=3) is not True:
        return False
    for kind in ("rawKeyDown", "keyUp"):
        response = await driver._cdp("Input.dispatchKeyEvent", {"type":kind,"key":"a","code":"KeyA","windowsVirtualKeyCode":65,"modifiers":2}, timeout=3, _retry=False)
        if "error" in response:
            return False
    if await driver._js_strict("(()=>{" + exact + "return document.activeElement===e&&getSelection().toString()===p.text;})()", timeout=3) is not True:
        return False
    for kind in ("rawKeyDown", "keyUp"):
        response = await driver._cdp("Input.dispatchKeyEvent", {"type":kind,"key":"Backspace","code":"Backspace","windowsVirtualKeyCode":8}, timeout=3, _retry=False)
        if "error" in response:
            return False
    if await wait_dom(driver, blank_predicate(temporary, document), 3):
        logger.info("Archived plain draft and verified empty fresh composer")
        return True
    return False
