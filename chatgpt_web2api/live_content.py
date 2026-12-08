"""Incremental, content-only projection of an append-only reply.

Never streams envelope syntax, tool arguments, or refusal fields.
Full reply validation remains the responsibility of the JSON bridge.
"""
import json
import os
import re

from .json_bridge import MAX_REPLY, BridgeError, EXTERIOR, LABEL

_PREFIX = re.compile(r'\A[ \t\r\n]*\{[ \t\r\n]*"content"[ \t\r\n]*:[ \t\r\n]*"')
_HEX = frozenset("0123456789abcdefABCDEF")
_SIMPLE = frozenset('"\\/bfnrt')


# Same allowlisted opening forms as json_bridge.reply_object. A partial
# prefix is provisional: the complete closing wrapper and strict envelope
# are still checked before any tool calls or successful terminal frame.
_TAG_OPEN = re.compile(r"\A<(?:answer|output|result|response|json|escape)>", re.IGNORECASE)
_FENCE_OPEN = re.compile(r"\A[ \t]*```(?:json)?[ \t]*\r?\n", re.IGNORECASE)
_PREFIX_LIMIT = 1024


def content_start(probe):
    """Recognize only a content-first object at an allowed envelope boundary."""
    text = probe.lstrip(EXTERIOR)
    labelled = False
    for _ in range(2):
        m = LABEL.match(text)
        if not m:
            break
        labelled = True
        text = text[m.end():].lstrip(EXTERIOR)
    shape = "json_label" if labelled else "object"
    wrapper = _TAG_OPEN.match(text)
    extra_opener=0
    if wrapper is None and text.startswith("<<") and os.getenv("KESTREL_STREAM_GUARD","1")=="1":
        wrapper = _TAG_OPEN.match(text[1:])
        if wrapper is not None:
            extra_opener=1
    if wrapper:
        shape = "tagged_json_repair" if extra_opener else "tagged_json"
        text = text[extra_opener+wrapper.end():].lstrip(EXTERIOR)
    else:
        wrapper = _FENCE_OPEN.match(text)
        if wrapper:
            shape = "json_fence"
            text = text[wrapper.end():].lstrip(EXTERIOR)
    m = _PREFIX.match(text)
    if m is None:
        return None
    return len(probe)-len(text)+m.end(), shape


class ContentStream:
    def __init__(self, *, plain=False):
        self.plain = plain
        self.raw_count = 0
        self.pending = ""
        self.started = plain
        self.closed = False
        self.disabled = False
        self.emitted = ""
        self.frames = 0
        self.wrapper = "plain" if plain else None
        self.fallback_reason = None
        self._replay_prefix = ""
        self.revisions = 0

    def rebase(self, snapshot):
        """Reproject a revised raw snapshot without replaying visible content.

        A partial replacement may be shorter than the delivered prefix. Hold
        output until its decoded text catches up; on conflict freeze only
        live projection. The final validated reply decides success or error.
        """
        self.revisions += 1
        self.raw_count = 0
        self.pending = ""
        self.started = self.plain
        self.closed = False
        self.disabled = False
        self.wrapper = "plain" if self.plain else None
        self.fallback_reason = None
        self._replay_prefix = self.emitted
        return self.feed(snapshot)

    def _invalid(self):
        if self.emitted and (self.plain or os.getenv("KESTREL_STREAM_GUARD","1") != "1"):
            raise BridgeError("Live content is not append-only valid text")
        # Freeze the projection, not the network collector. StreamGuard may
        # validate the completed envelope; remaining() still checks the exact
        # emitted prefix before any additional content or tool calls.
        self.disabled = True
        self.fallback_reason = "invalid_content"
        self.pending = ""
        return ""

    def feed(self, delta):
        content = self._decode(delta)
        if not self._replay_prefix or not content:
            return content
        prefix = self._replay_prefix
        if prefix.startswith(content):
            self._replay_prefix = prefix[len(content):]
            return ""
        if content.startswith(prefix):
            self._replay_prefix = ""
            return content[len(prefix):]
        self.disabled = True
        self.pending = ""
        self.fallback_reason = "revision_content_conflict"
        return ""

    def _decode(self, delta):
        if not isinstance(delta, str):
            return self._invalid()
        self.raw_count += len(delta)
        if self.raw_count > MAX_REPLY:
            return self._invalid()
        if self.disabled or self.closed:
            return ""
        if self.plain:
            if any(0xD800 <= ord(c) <= 0xDFFF for c in delta):
                return self._invalid()
            return delta
        self.pending += delta
        if not self.started:
            match = content_start(self.pending[:_PREFIX_LIMIT])
            if not match:
                # Never search arbitrary prose, nested wrappers or tool
                # arguments for a content key. Keep the final-only path.
                if len(self.pending) >= _PREFIX_LIMIT:
                    self.disabled = True
                    self.fallback_reason = "prefix_not_recognized"
                    self.pending = ""
                return ""
            offset, self.wrapper = match
            self.pending = self.pending[offset:]
            self.started = True
        data = self.pending
        i = 0
        out = []
        while i < len(data):
            c = data[i]
            if c == '"':
                self.closed = True
                self.pending = ""
                return "".join(out)
            if c != "\\":
                if ord(c) < 32 or 0xD800 <= ord(c) <= 0xDFFF:
                    return self._invalid()
                out.append(c)
                i += 1
                continue
            if len(data) - i < 2:
                break
            esc = data[i+1]
            if esc in _SIMPLE:
                end = i+2
            elif esc == "u":
                if len(data) - i < 6:
                    break
                digits = data[i+2:i+6]
                if not all(c in _HEX for c in digits):
                    return self._invalid()
                cp = int(digits,16)
                end = i+6
                if 0xD800 <= cp <= 0xDBFF:
                    if len(data)-i < 12:
                        break
                    low = data[i+8:i+12]
                    if (data[i+6:i+8] != "\\u" or not all(c in _HEX for c in low)
                            or not 0xDC00 <= int(low,16) <= 0xDFFF):
                        return self._invalid()
                    end = i+12
                elif 0xDC00 <= cp <= 0xDFFF:
                    return self._invalid()
            else:
                return self._invalid()
            out.append(json.loads('"' + data[i:end] + '"'))
            i = end
        self.pending = data[i:]
        return "".join(out)

    def remaining(self, content):
        if not self.emitted:
            return content
        if not isinstance(content,str) or not content.startswith(self.emitted):
            raise BridgeError("Live content differs from verified final reply")
        return content[len(self.emitted):]
