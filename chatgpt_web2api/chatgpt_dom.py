"""ChatGPT DOM interaction — composer/send-button/rate-limit DOM helpers.

Phase 5 PR3 extraction (no behavior change). Owns the ChatGPT-composer
interaction surface that was previously inlined in ``CDPDriver``:

  - composer selectors (``COMPOSER_SELECTOR`` etc.)
  - composer presence / send-readiness (``_has_composer``,
    ``_wait_for_composer``, ``_ensure_send_ready``)
  - message typing / verification (``type_message``,
    ``_detect_select_all_modifier``, ``_verify_composer_text``)
  - send button click (``click_send``)
  - rate-limit popup dismissal (``dismiss_rate_limit``)
  - selector-drift diagnostics (``_capture_selector_diagnostic``)

The driver-reference collaborator seam: ``ChatGPTDom`` holds a reference to
its owning ``CDPDriver`` and reaches through it for the CDP transport
(``_js`` / ``_js_strict`` / ``_cdp``), for shared mutable state
(``_breakers``, ``_current_conv_id``), and for navigation peers
(``navigate_new_chat``). None of that state migrates into this module — it
stays on the driver so external attribute reads and test stubs keep working
unchanged.

Boundary: this module is the ChatGPT page DOM-interaction layer. Connection
lifecycle, navigation (``navigate_new_chat`` / ``navigate_conversation`` /
``navigate_gpt`` / ``select_model``), ``send_and_stream`` orchestration, and
conversation-id ownership stay in ``cdp_driver.py``.

Breaker rule: three methods record ``BreakerKind.COMPOSER_SEND_READINESS``
failures/successes. The breaker registry STAYS on the driver; this module
only calls ``record_failure`` / ``record_success`` through
``self._driver._breakers``. No breaker-policy code moves.

Call-rule inside ChatGPTDom method bodies — every internal call routes
through ``self._driver`` (NOT ``self``) to preserve monkeypatch interception
on the driver-facing seam (the PR2 lesson):

  transport:        self._driver._js(...)
                    self._driver._js_strict(...)
                    self._driver._cdp(...)
  moved DOM peers:  self._driver._verify_composer_text(...)
                    self._driver._detect_select_all_modifier(...)
                    self._driver._has_composer(...)
                    self._driver._capture_selector_diagnostic(...)
  navigation:       self._driver.navigate_new_chat(...)
  breaker:          self._driver._breakers.record_failure(...)
                    self._driver._breakers.record_success(...)
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import time
import unicodedata

from .breakers import BreakerKind
from .selectors import selectors, visible_editor

logger = logging.getLogger(__name__)


ATTACHMENT_PROMPT = "Read the attached text file as the full message and respond to its request."

# Resolve the editor first, then narrow send candidates to its form.
COMPOSER_SELECTOR = selectors()["composer"]["editor"]
COMPOSER_FALLBACK_SELECTOR = selectors()["composer"]["fallback"]
SEND_BUTTON_SELECTOR = selectors()["send"]["label"]
SEND_BUTTON_FALLBACK_SELECTOR = selectors()["send"]["test_id"]

# Send-button readiness poll. After a prior send completes (or under parallel
# mode, where the MutationLock releases the instant a send finishes), ChatGPT's
# composer can take several seconds to re-enable the send button — the composer
# stays in a "sending"/"regenerating" state with the button disabled or absent
# until the UI settles. The historical 3s budget (range(10) * 0.3s) was too
# tight for back-to-back same-tab sends and surfaced as intermittent
# "no send button" 500s. 10s covers observed reset times without hanging
# indefinitely on a genuinely broken composer.
SEND_BUTTON_POLL_MAX_WAIT_S = 10.0


class ChatGPTDom:
    """ChatGPT-composer DOM interaction, composed by ``CDPDriver``.

    Constructed once in ``CDPDriver.__init__`` and stored as
    ``self._dom``. The driver keeps thin delegating methods for every
    method here so its public/private API surface is byte-identical to
    pre-extraction.
    """

    def __init__(self, driver) -> None:
        self._driver = driver

    # ── Send readiness ────────────────────────────────────────

    async def _has_composer(self) -> bool:
        """Is a send-capable composer present on the live tab?

        True only when one of the known composer selectors matches. The home/
        landing page is auth-valid but NOT send-valid: it has a different,
        unnamed textarea that none of these selectors match, so a tab on
        ``chatgpt.com/`` (or any non-chat page) returns False. Authentication
        and send-readiness are separate invariants — this one is send-readiness.
        """
        # Imported lazily to avoid a module-load circular dependency.
        from .cdp_driver import CDPJSError

        d = self._driver
        try:
            result = await d._js(
                "(function(){"
                f"  return JSON.stringify({{"
                f"    ready: !!{visible_editor(json.dumps(COMPOSER_SELECTOR))}"
                f"         || !!{visible_editor(json.dumps(COMPOSER_FALLBACK_SELECTOR))}"
                "  });"  # {{ opens the object literal; a single } closes it
                "})()"
            )
            return json.loads(result).get("ready") is True
        except (json.JSONDecodeError, TypeError, CDPJSError):
            return False

    async def _wait_for_composer(self, timeout: float = 8) -> bool:
        """Poll until a composer appears, or *timeout* seconds elapse.

        Returns True if a composer is present within the window, False on
        timeout. Never raises — callers decide fail-closed behavior. The
        composer on the home shell hydrates a few seconds after the sidebar,
        so a single probe races it; this wait absorbs that render delay.
        """
        from .dom_wait import wait_dom
        d = self._driver
        predicate = (
            "() => !!" + visible_editor(json.dumps(COMPOSER_SELECTOR))
            + " || !!" + visible_editor(json.dumps(COMPOSER_FALLBACK_SELECTOR))
        )
        return await wait_dom(d, predicate, timeout)

    async def _ensure_send_ready(self) -> None:
        """Guarantee the live tab can accept a typed message.

        ``connect()`` may attach to a ``chatgpt.com/`` home/landing tab (or
        adopt an arbitrary existing ChatGPT tab). Such a tab is auth-valid but
        not send-valid: it lacks the real composer, so the very next
        ``type_message`` would raise "No composer found" and — through the REST
        layer — surface as an opaque "no close frame received or sent" 500.
        This normalizes the tab into a usable chat page before ``connect()``
        returns, establishing the invariant the rest of the driver assumes:
        a connected driver is a send-capable driver.

        The composer renders lazily on the home shell (the sidebar hydrates
        first, the composer seconds later), so a single ``_has_composer``
        probe races the render. We poll briefly first; only if that window
        passes without a composer do we navigate (to ``?model=auto``, which
        renders the real composer — see ``navigate_new_chat``) and re-check.
        """
        d = self._driver
        if await d._wait_for_composer(timeout=8):
            return
        logger.info(
            "Attached tab has no composer after waiting; navigating to a new chat "
            "to become send-ready"
        )
        await d.navigate_new_chat()  # navigates to ?model=auto + polls composer
        if not await d._wait_for_composer(timeout=5):
            await d._capture_selector_diagnostic("composer (connect send-ready)")
            if d._breakers:
                d._breakers.record_failure(BreakerKind.COMPOSER_SEND_READINESS)
            from .cdp_driver import SendReadinessError

            raise SendReadinessError("No composer found after navigating to a new chat")

    # ── Message typing ────────────────────────────────────────

    async def type_message(self, text: str) -> str:
        """Populate the composer and return the text expected in its send POST."""
        d = self._driver
        # Focus and inspect the same editor in one round trip. A failed
        # focus is not a valid input target; never type into the active page
        # merely because a matching element exists.
        focus_result = await d._js_strict(
            "(()=>{"
            f"let e={visible_editor(json.dumps(COMPOSER_SELECTOR))};"
            "let target='composer';"
            f"if(!e){{e={visible_editor(json.dumps(COMPOSER_FALLBACK_SELECTOR))};target='fallback';}}"
            "if(!e||e.matches(':disabled,[aria-disabled=true],[readonly]')||"
            "!(e.isContentEditable||e.tagName==='TEXTAREA'))return null;"
            "e.focus();if(e!==document.activeElement)return null;"
            "return {target,empty:!(e.value||e.textContent||'').trim()};})()"
        )
        if (not isinstance(focus_result, dict)
                or focus_result.get("target") not in {"composer", "fallback"}
                or type(focus_result.get("empty")) is not bool):
            await d._capture_selector_diagnostic("composer (type_message)")
            if d._breakers:
                d._breakers.record_failure(BreakerKind.COMPOSER_SEND_READINESS)
            from .cdp_driver import SendReadinessError
            raise SendReadinessError("No focusable editable composer found")
        focused_target = focus_result["target"]

        if sys.platform == "win32":
            return await self._paste_message(text, focused_target)

        if (focused_target == "composer" and len(text) > 4096) or focus_result["empty"]:
            await self._insert_message(text, focused_target)
        else:
            await self._select_and_insert(text, focused_target)
        # Verify the composer holds EXACTLY the intended input (canonicalized),
        # not just "is non-empty". With ProseMirror contenteditable, a stale or
        # partially-cleared composer passes a non-empty check while corrupting
        # the prompt — so we compare canonical editor-visible text. A mismatch ends this attempt.
        verify_selector = (
            COMPOSER_SELECTOR if focused_target == "composer" else COMPOSER_FALLBACK_SELECTOR
        )
        verified = await d._verify_composer_text(verify_selector, text)
        deadline = time.monotonic() + 1.25
        while not verified and time.monotonic() < deadline:
            await asyncio.sleep(.075)
            verified = await d._verify_composer_text(verify_selector, text)
        if not verified:
            from .cdp_driver import SendReadinessError
            if d._breakers:
                d._breakers.record_failure(BreakerKind.COMPOSER_SEND_READINESS)
            raise SendReadinessError("Composer text mismatch; stopped before sending.")
        logger.info("Typed message (%d characters)", len(text))

        return text

    async def _write_windows_clipboard(self, text: str) -> None:
        from .cdp_driver import SendReadinessError

        # Feed text through stdin so the prompt is absent from process arguments.
        proc = await asyncio.create_subprocess_exec(
            "powershell.exe", "-NoProfile", "-NonInteractive", "-STA", "-Command",
            "$ErrorActionPreference = 'Stop'; "
            "[Console]::InputEncoding = [System.Text.Encoding]::UTF8; "
            "Set-Clipboard -Value ([Console]::In.ReadToEnd())",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            await asyncio.wait_for(proc.communicate(text.encode("utf-8")), timeout=10)
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
        if proc.returncode:
            raise SendReadinessError("Windows clipboard write failed")

    async def _clipboard_key(self, key: str, code: str, virtual_key: int, modifiers: int) -> None:
        from .cdp_driver import SendReadinessError

        for event in ("rawKeyDown", "keyUp"):
            result = await self._driver._cdp("Input.dispatchKeyEvent", {
                "type": event, "key": key, "code": code,
                "windowsVirtualKeyCode": virtual_key, "modifiers": modifiers,
            }, _retry=False)
            if "error" in result:
                raise SendReadinessError("Chrome declined a composer keyboard event")

    async def _paste_message(self, text: str, focused_target: str) -> str:
        from .cdp_driver import SendReadinessError

        d = self._driver
        selector = COMPOSER_SELECTOR if focused_target == "composer" else COMPOSER_FALLBACK_SELECTOR
        probe = """(() => {
            const editor = __EDITOR__;
            if (!editor || editor !== document.activeElement) return 'unfocused';
            const form = editor.closest('form');
            const attachment = form && [...form.querySelectorAll(
                '[data-testid="remove-attachment"], [data-testid="remove-file"], ' +
                'button[aria-label*="remove attachment" i], button[aria-label*="remove file" i], ' +
                'button[aria-label*="remove pasted text" i]'
            )].some(button => button.getClientRects().length > 0);
            if (attachment) return 'attachment';
            return (editor.value || editor.textContent || '').trim() ? 'text' : 'empty';
        })()"""
        probe = probe.replace("__EDITOR__", visible_editor("__D.selector"))
        data = {"selector": selector}
        if await d._js_with_data_strict(probe, data) not in {"text", "empty"}:
            raise SendReadinessError("Composer is unfocused or contains an existing attachment")
        await self._clipboard_key("a", "KeyA", 65, 2)
        await self._clipboard_key("Backspace", "Backspace", 8, 0)
        if await d._js_with_data_strict(probe, data) != "empty":
            raise SendReadinessError("Composer could not be cleared before paste")
        await self._write_windows_clipboard(text)
        if await d._js_with_data_strict(probe, data) != "empty":
            raise SendReadinessError("Composer changed before paste")
        await self._clipboard_key("v", "KeyV", 86, 2)

        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            await asyncio.sleep(0.5)
            state = await d._js_with_data_strict(probe, data)
            if state == "attachment":
                if not await d._verify_composer_text(selector, ""):
                    raise SendReadinessError("Composer has both text and an attachment after paste")
                await self._insert_message(ATTACHMENT_PROMPT, focused_target)
                if (not await d._verify_composer_text(selector, ATTACHMENT_PROMPT)
                        or await d._js_with_data_strict(probe, data) != "attachment"):
                    raise SendReadinessError("Could not verify the attachment and response instruction")
                logger.info("Clipboard paste produced an attachment; reply instruction added")
                return ATTACHMENT_PROMPT
            if state == "text" and await d._verify_composer_text(selector, text):
                logger.info("Clipboard paste verified (%d characters)", len(text))
                return text
        raise SendReadinessError("Clipboard paste could not be verified; stopped before sending")

    async def _select_and_insert(self, text: str, focused_target: str) -> None:
        from .cdp_driver import SendReadinessError
        from .dom_wait import wait_dom
        d = self._driver
        selector = COMPOSER_SELECTOR if focused_target == "composer" else COMPOSER_FALLBACK_SELECTOR
        editor = visible_editor(json.dumps(selector))
        selected = (
            "()=>{const e="+editor+";if(!e||e!==document.activeElement)return false;"
            "if(e.tagName==='TEXTAREA')return e.selectionStart===0&&e.selectionEnd===e.value.length;"
            "const s=getSelection();if(!s||s.rangeCount!==1||!e.contains(s.anchorNode)||!e.contains(s.focusNode))return false;"
            "const r=document.createRange();r.selectNodeContents(e);return s.getRangeAt(0).toString()===r.toString();}"
        )
        if await d._js_strict("("+selected+")()",timeout=3) is not True:
            select_all_mods = await d._detect_select_all_modifier()
            for event in ("rawKeyDown","keyUp"):
                result=await d._cdp("Input.dispatchKeyEvent",{
                    "type":event,"key":"a","code":"KeyA","windowsVirtualKeyCode":65,
                    "modifiers":select_all_mods,
                },_retry=False)
                if "error" in result:
                    raise SendReadinessError("Composer selection rejected")
            if not await wait_dom(d,selected,timeout=1.25):
                raise SendReadinessError("Full composer selection could not be verified")
        if await d._js_strict("("+selected+")()",timeout=3) is not True:
            raise SendReadinessError("Composer selection changed before insertion")
        await self._insert_message(text, focused_target)

    async def _insert_message(self, text: str, focused_target: str) -> None:
        """Insert consecutive slices once, without replay after an uncertain result."""
        from .cdp_driver import SendReadinessError
        d = self._driver
        selector = COMPOSER_SELECTOR if focused_target == "composer" else COMPOSER_FALLBACK_SELECTOR
        chunk_size = 4096
        if len(text) > chunk_size and focused_target == "composer":
            logger.info("Long message input (revision 7): %d characters, one editor insertion",
                        len(text))
            inserted = await d._js_with_data_strict(
                """(() => {
                    const el = __EDITOR__;
                    if (!el || el !== document.activeElement || !el.isContentEditable)
                        return false;
                    const selection = window.getSelection();
                    if (!selection) return false;
                    const range = document.createRange();
                    range.selectNodeContents(el);
                    selection.removeAllRanges();
                    selection.addRange(range);
                    return document.execCommand('insertText', false, __D.text);
                })()""".replace("__EDITOR__", visible_editor("__D.selector")),
                {"selector": selector, "text": text.replace("\r\n", "\n").replace("\r", "\n")},
                timeout=60,
            )
            if inserted is not True:
                raise SendReadinessError("Chrome declined the one-step editor insertion")
            return
        if len(text) > chunk_size:
            logger.info("Long message input (revision 6): %d characters, CDP slices",
                        len(text))
        offset = 0
        while offset < len(text):
            end = min(offset + chunk_size, len(text))
            if text[end-1:end+1] == "\r\n":
                end -= 1
            if len(text) > chunk_size:
                focused = await d._js_strict(
                    f"{visible_editor(json.dumps(selector))} === document.activeElement")
                if focused not in (True, "true"):
                    raise SendReadinessError(f"Composer lost focus after {offset} characters")
            result = await d._cdp("Input.insertText", {"text": text[offset:end]},
                                  timeout=30 if len(text) > chunk_size else 15, _retry=False)
            if "error" in result:
                raise SendReadinessError(f"Chrome rejected input at character {offset}")
            offset = end

    async def _detect_select_all_modifier(self) -> int:
        """Return the CDP modifiers value for select-all on the live platform.

        ``2`` = Ctrl (Windows/Linux), ``4`` = Cmd (macOS). Probed once via
        ``navigator.userAgentData``/``navigator.platform`` so the keyboard
        select-all doesn't silently no-op on macOS (where Cmd, not Ctrl,
        selects all). Falls back to Ctrl (2) on any probe failure.
        """
        # Imported lazily to avoid a module-load circular dependency.
        from .cdp_driver import CDPJSError

        d = self._driver
        try:
            ua = await d._js_strict(
                "(navigator.userAgentData && navigator.userAgentData.platform)"
                " || navigator.platform || ''"
            )
            if ua and "mac" in ua.lower():
                return 4
        except CDPJSError:
            pass
        return 2

    async def _verify_composer_text(self, selector: str, expected: str) -> bool:
        """Canonical-equality check: does the composer hold *expected*?

        Compares editor-visible text with canonical normalization (NFC, CRLF→LF,
        NBSP→space) and tolerates at most one editor-added trailing newline.

        For a contenteditable ProseMirror div, neither ``innerText`` nor
        ``textContent`` reconstructs what the user typed across line breaks.
        The fix is a recursive DOM extractor that:
        - Walks all descendant nodes (not just immediate children)
        - Emits ``\\n`` for ``<br>`` elements
        - Joins top-level block children with ``\\n``
        - Does NOT strip the user's trailing newline (the Python-side
          tolerance handles editor-added trailing newlines)

        Legacy ``<textarea>`` still reads ``.value``, which is already exact.

        P0 (2026-07-12): ChatGPT code review (conv 6a52f0f3) found 4 defects:
        1. <br> inside <p> was invisible to textContent (lost newlines)
        2. Missing NFC normalization (combining accents failed)
        3. Unconditional trailing-newline strip corrupted user's trailing \\n
        4. Fixed 500ms delay instead of bounded polling
        """
        # Imported lazily to avoid a module-load circular dependency.
        from .cdp_driver import CDPJSError

        d = self._driver
        try:
            actual = await d._js_strict(
                "(function(){"
                f"  var el = {visible_editor(json.dumps(selector))};"
                "  if (!el) return null;"
                "  if (el.tagName === 'TEXTAREA') return el.value;"
                # Recursive DOM extractor: walks all descendant nodes,
                # emitting \n for <br> elements. Correctly handles
                # <p>line1<br>line2</p> which textContent renders as
                # "line1line2". (ChatGPT review, conv 6a52f0f3.)
                #
                # Scope: handles root-level <p>/<div> blocks with inline
                # descendants (what Input.insertText produces). Does NOT
                # reconstruct nested block boundaries (blockquote, lists) —
                # if ChatGPT changes its composer to nest blocks, this needs
                # a block-aware recursion update.
                "  function isPlaceholderBreakBlock(node) {"
                "    return ("
                "      node.nodeType === 1 &&"
                "      node.childNodes.length === 1 &&"
                "      node.firstChild.nodeType === 1 &&"
                "      node.firstChild.tagName === 'BR'"
                "    );"
                "  }"
                "  function extractText(node) {"
                "    if (node.nodeType === 3) return (node.nodeValue || '').replace(/\\u00a0/g, ' ');"
                "    if (node.nodeType !== 1) return '';"
                "    if (node.classList.contains('ProseMirror-trailingBreak')) return '';"
                "    if (node.tagName === 'BR') return '\\n';"
                "    var text = '';"
                "    for (var i = 0; i < node.childNodes.length; i++) {"
                "      text += extractText(node.childNodes[i]);"
                "    }"
                "    return text;"
                "  }"
                # Walk immediate children of the composer element.
                # Each block-level child contributes its extracted text.
                # A placeholder <br>-only block (<p><br></p>) is treated as
                # an empty string so the join produces the correct number of
                # newlines (one from the join, not one from the <br> too).
                "  var parts = [];"
                "  for (var i = 0; i < el.childNodes.length; i++) {"
                "    var child = el.childNodes[i];"
                "    if (child.nodeType === 3) {"
                "      var t = (child.nodeValue || '').replace(/\\u00a0/g, ' ');"
                "      if (t) parts.push(t);"
                "    } else if (child.nodeType === 1) {"
                "      parts.push(isPlaceholderBreakBlock(child) ? '' : extractText(child));"
                "    }"
                "  }"
                "  return parts.join('\\n');"
                "})()"
            )
        except CDPJSError:
            logger.warning("Composer verification: CDP read failed (expected_chars=%d)", len(expected))
            return False
        if not isinstance(actual, str):
            logger.warning("Composer verification: editor text unavailable (expected_chars=%d)",
                           len(expected))
            return False
        # NFC normalization: handles composed/decomposed Unicode sequences
        # (e.g., é as 'e'+U+0301 vs U+00E9). The turn-anchor matcher already
        # uses NFC; this brings the verifier to parity.
        canon_actual = unicodedata.normalize("NFC", actual.replace("\r\n", "\n").replace("\r", "\n").replace("\u00a0", " "))
        canon_expected = unicodedata.normalize("NFC", expected.replace("\r\n", "\n").replace("\r", "\n").replace("\u00a0", " "))
        # ProseMirror wraps input in a <p> and may append a trailing block
        # newline. Tolerate AT MOST ONE editor-added trailing newline — but
        # never strip a user-intended trailing newline. So accept an exact
        # match, OR actual == expected + one editor newline.
        if canon_actual == canon_expected or canon_actual == canon_expected + "\n":
            return True
        offset = next((i for i,(a,b) in enumerate(zip(canon_actual, canon_expected)) if a != b),
                      min(len(canon_actual), len(canon_expected)))
        logger.warning("Composer mismatch: expected_chars=%d actual_chars=%d first_difference=%d",
                       len(canon_expected), len(canon_actual), offset)
        return False

    async def click_send(self) -> None:
        """Dispatch a single click at the visible composer send button."""
        from .cdp_driver import SendReadinessError
        from .dom_wait import wait_dom
        from .kestrel import mark

        d = self._driver
        probe = """(() => {
            const editor = __EDITOR__;
            if (!editor) return JSON.stringify({status: 'composer missing'});
            const form = editor.closest('form');
            const groups = [
                document.querySelectorAll(__D.testId),
                form ? form.querySelectorAll(__D.label) : [],
                form ? form.querySelectorAll(__D.submit) : []
            ];
            for (const group of groups) {
                for (const button of group) {
                    if (form && !form.contains(button) && button.form !== form) continue;
                    if (button.matches(':disabled,[aria-disabled="true"],[data-testid="stop-button"]'))
                        continue;
                    const rect = button.getBoundingClientRect();
                    const x = rect.left + rect.width / 2;
                    const y = rect.top + rect.height / 2;
                    if (rect.width && rect.height && button.contains(document.elementFromPoint(x, y)))
                        return JSON.stringify({status: 'ready', x, y});
                }
            }
            return JSON.stringify({status: 'send button absent, disabled, or covered'});
        })()"""
        probe = probe.replace("__EDITOR__", visible_editor("__D.editor"))
        locator_data = {
            "editor": COMPOSER_SELECTOR + ", " + COMPOSER_FALLBACK_SELECTOR,
            "testId": SEND_BUTTON_FALLBACK_SELECTOR,
            "label": SEND_BUTTON_SELECTOR,
            "submit": selectors()["send"]["form_submit"],
        }
        probe_started = time.monotonic()
        mark("send_ready_start")
        deadline = probe_started + SEND_BUTTON_POLL_MAX_WAIT_S
        # The owned background path already ran the live submission guard.
        # Combine hit-testing and the single activation in one CDP command.
        # "unsupported" proves no click occurred; uncertain results raise.
        import os
        from .rest_owned_pool import BackgroundLease
        foreground=getattr(d,"_foreground_lease",None)
        if os.getenv("W2A_DOM_FUNCTION_SEND","0")=="1" and isinstance(foreground,BackgroundLease):
            from .dom_function_submit import activate_if_supported
            foreground.assert_identity()
            mark("send_ready_end")
            mark("send_dispatch_start")
            if await activate_if_supported(d,locator_data):
                mark("send_dispatch_end")
                return
            await foreground.verify()
        # Fast path is a fresh hit-test. For delayed readiness, observe the
        # same predicate without mutating the page, then re-read coordinates.
        state = json.loads(await d._js_with_data_strict(probe, locator_data, timeout=3))
        if state["status"] != "ready":
            predicate = ("()=>{const __D="+json.dumps(locator_data)+
                         ";return JSON.parse("+probe+").status==='ready';}")
            remaining = deadline - time.monotonic()
            ready = remaining > 0 and await wait_dom(d, predicate, timeout=remaining)
            if ready:
                # A guard must still pass after a delayed wait. No replay if
                # dispatch later fails or its outcome is uncertain.
                foreground = getattr(d, "_foreground_lease", None)
                if foreground is not None:
                    await foreground.verify()
                elif getattr(d, "_submission_guard", None) is not None:
                    await d._submission_guard(d)
                state = json.loads(await d._js_with_data_strict(probe, locator_data, timeout=3))
            if not ready or state["status"] != "ready":
                if d._breakers:
                    d._breakers.record_failure(BreakerKind.COMPOSER_SEND_READINESS)
                raise SendReadinessError(state["status"] if not ready else "Send readiness changed")
        mark("send_ready_end",replace=True)
        mark("send_dispatch_start",replace=True)

        import os
        if os.getenv("W2A_TIMING_PROFILE","0") == "1":
            logger.info("V10 readiness probe %.3fms",(time.monotonic()-probe_started)*1000)
        if os.getenv("W2A_DOM_FUNCTION_SEND","0") == "1":
            from .dom_function_submit import activate_if_supported
            started=time.monotonic()
            if await activate_if_supported(d,locator_data):
                logger.info("V9 DOM function activated in %.3fs",time.monotonic()-started)
                mark("send_dispatch_end")
                return
            # An explicitly selected activation mode never falls through to a
            # second input path. Unsupported and uncertain outcomes stop here.
            raise SendReadinessError("DOM activation not supported for current editor or Send control")
        if os.getenv("W2A_STANDARD_SUBMIT","0") == "1":
            from .standard_submit import submit_if_supported
            started=time.monotonic()
            if await submit_if_supported(d,locator_data):
                logger.info("V9 standard form submit dispatched in %.3fs",time.monotonic()-started)
                mark("send_dispatch_end")
                return
            logger.info("V9 native submit unsupported; using existing UI path")
        for event, buttons in (("mousePressed", 1), ("mouseReleased", 0)):
            result = await d._cdp("Input.dispatchMouseEvent", {
                "type": event, "x": state["x"], "y": state["y"],
                "button": "left", "buttons": buttons, "clickCount": 1,
            }, _retry=False)
            if "error" in result:
                raise SendReadinessError(f"Chrome rejected send click ({event})")
        mark("send_dispatch_end")
        logger.info("Send click dispatched (revision 8)")

    # ── Rate-limit popup ──────────────────────────────────────

    async def dismiss_rate_limit(self) -> bool:
        """Dismiss ChatGPT's 'Too many requests' pop-up by clicking 'Got it'.

        Targets the pop-up by its text ('Too many requests') rather than fragile
        class names: find the ``[role=dialog]`` whose text matches, then click
        the button inside it whose text is 'Got it'. After clicking, re-scan the
        page to confirm the pop-up cleared.

        Best-effort: never raises. Returns True if the pop-up is gone after the
        attempt, False if it couldn't be dismissed (button missing, or the
        limit persists), None if the status is unknown (scan error — the
        click may have succeeded but we can't confirm). Callers should retry
        on False but NOT on None, to avoid hammering an already-dismissed pop-up.
        """
        d = self._driver
        click_js = (
            "(function(){"
            "  try {"
            "    var dlgs = document.querySelectorAll('[role=dialog]');"
            "    var target = null;"
            "    for (var i = 0; i < dlgs.length; i++) {"
            "      if (/too many requests/i.test(dlgs[i].innerText || '')) { target = dlgs[i]; break; }"
            "    }"
            "    if (!target) return JSON.stringify({clicked: false});"
            "    var btns = target.querySelectorAll('button');"
            "    var btn = null;"
            "    for (var j = 0; j < btns.length; j++) {"
            "      if ((btns[j].innerText || '').trim().toLowerCase() === 'got it') { btn = btns[j]; break; }"
            "    }"
            "    if (!btn) return JSON.stringify({clicked: false});"
            "    btn.click();"
            "    return JSON.stringify({clicked: true});"
            "  } catch(e) { return JSON.stringify({clicked: false, error: e.message}); }"
            "})()"
        )
        try:
            click_raw = await d._js_strict(click_js, timeout=10)
            clicked = json.loads(click_raw).get("clicked", False) if click_raw else False
        except Exception:  # best-effort: never raise
            logger.warning("dismiss_rate_limit: click failed", exc_info=True)
            return None  # unknown — don't trigger retry storm
        if not clicked:
            return False

        # Re-scan to confirm the pop-up cleared.
        try:
            scan = await d._js_strict(
                "(function(){var t=(document.body&&document.body.innerText)||'';"
                "return JSON.stringify({text:t.slice(0,4000)});})()",
                timeout=10,
            )
            text = json.loads(scan).get("text", "") if scan else ""
        except Exception:
            # #19: If the re-scan errors, the status is unknown (not False).
            # Returning False would trigger a retry storm against an already-
            # dismissed pop-up; returning None lets callers skip the retry.
            return None
        from .cdp_driver import is_rate_limited_text

        return not is_rate_limited_text(text)

    # ── Diagnostics ───────────────────────────────────────────

    async def _capture_selector_diagnostic(self, selector_name: str) -> None:
        """#5 / P2.5: Capture DOM state when a selector fails to match.

        Logs a rich diagnostic snapshot so selector drift and send-readiness
        failures are diagnosable without W2A_DIAGNOSE=1. Called at the point of
        selector failure (e.g. 'no send button', 'No textarea'). Best-effort —
        never raises.

        P2.5 (2026-07-09): expanded from url/title/body/button_count to include
        send-readiness-specific fields (ChatGPT's proposed readiness snapshot):
        - composer_found / composer_text_length / composer_enabled: distinguishes
          "text didn't land" (injection failed) from "selector drifted"
        - send_candidates_count / enabled_send_candidates_count: how many buttons
          match a broad send heuristic, and how many are enabled
        - stop_button_present / generating_indicator_present: is a generation
          in progress (the send button is replaced by stop during generation)
        """
        d = self._driver
        try:
            snapshot = await d._js_strict(
                "(function(){"
                f"  var composer = {visible_editor(json.dumps(COMPOSER_SELECTOR))}"
                f"       || {visible_editor(json.dumps(COMPOSER_FALLBACK_SELECTOR))};"
                "  var sendCandidates = document.querySelectorAll('button[type=\"submit\"], button[aria-label*=\"Send\" i], button[data-testid=\"send-button\"]');"
                "  var enabledSend = Array.prototype.filter.call(sendCandidates, function(b){ return !b.disabled; });"
                "  var stopBtn = document.querySelector('[data-testid=\"stop-button\"], button[aria-label*=\"Stop\" i]');"
                "  return JSON.stringify({"
                "    url: location.href,"
                "    title: document.title,"
                "    body_preview: (document.body && document.body.innerText || '').slice(0, 300),"
                "    button_count: document.querySelectorAll('button').length,"
                "    textarea_count: document.querySelectorAll('textarea').length,"
                "    composer_found: !!composer,"
                "    composer_text_length: composer ? (composer.innerText || composer.value || '').length : 0,"
                "    composer_enabled: composer ? !composer.disabled : false,"
                "    send_candidates_count: sendCandidates.length,"
                "    enabled_send_candidates_count: enabledSend.length,"
                "    stop_button_present: !!stopBtn,"
                "    generating_indicator_present: !!document.querySelector('[class*=\"result-thinking\"], [class*=\"generating\"]')"
                "  });"
                "})()",
                timeout=5,
            )
            logger.warning("Selector drift diagnostic (%s): %s", selector_name, snapshot)
        except Exception:
            logger.warning("Selector drift diagnostic (%s): capture failed", selector_name)
