"""Incremental, content-only projection of an append-only reply.

Never streams envelope syntax, tool arguments, or refusal fields.
Full reply validation remains the responsibility of the JSON bridge.
"""
import json
import os
import re

from .json_bridge import MAX_REPLY, BridgeError

_PREFIX = re.compile(r'\A[ \t\r\n]*\{[ \t\r\n]*"content"[ \t\r\n]*:[ \t\r\n]*"')
_HEX = frozenset("0123456789abcdefABCDEF")
_SIMPLE = frozenset('"\\/bfnrt')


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

    def _invalid(self):
        if self.emitted and (self.plain or os.getenv("KESTREL_STREAM_GUARD","1") != "1"):
            raise BridgeError("Live content is not append-only valid text")
        # Freeze the projection, not the network collector. StreamGuard may
        # validate the completed envelope; remaining() still checks the exact
        # emitted prefix before any additional content or tool calls.
        self.disabled = True
        self.pending = ""
        return ""

    def feed(self, delta):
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
            match = _PREFIX.match(self.pending)
            if not match:
                # Small bounded probe: unsupported field order, wrappers,
                # null content etc. fall back to the verified final reply.
                if len(self.pending) > 1024:
                    self.disabled = True
                    self.pending = ""
                return ""
            self.pending = self.pending[match.end():]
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
