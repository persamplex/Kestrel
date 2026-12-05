"""Selectors grouped by the ChatGPT interface element they identify."""

from functools import cache
import json
import os
from pathlib import Path

DEFAULTS = {
    "composer": {
        "editor": 'div[role="textbox"]#prompt-textarea, div[role="textbox"].ProseMirror',
        "fallback": "textarea#prompt-textarea",
    },
    "send": {
        "test_id": 'button[data-testid="send-button"]',
        "label": 'button[aria-label*="Send" i]:not([data-testid="stop-button"])',
        "form_submit": 'button[type="submit"]',
    },
    "turn": {
        "root": "[data-turn-key]",
        "state": "[data-talvt-turn-state]",
        "user": "[data-message-author-role=user], .whitespace-pre-wrap",
        "assistant": "[data-message-author-role=assistant] .markdown, .markdown",
    },
}


def load_overrides(path):
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("Selector overrides must be a JSON object")
    for group, values in data.items():
        if group not in DEFAULTS or not isinstance(values, dict):
            raise ValueError(f"Unknown selector group or invalid object: {group}")
        for key, value in values.items():
            if key not in DEFAULTS[group] or not isinstance(value, str) or not value.strip():
                raise ValueError(f"Unknown selector or empty CSS selector: {group}.{key}")
    return data


@cache
def selectors():
    path = os.getenv("W2A_SELECTORS_FILE")
    overrides = load_overrides(path) if path else {}
    return {group: defaults | overrides.get(group, {}) for group, defaults in DEFAULTS.items()}


def visible_editor(selector_expression):
    """Build a JS expression that resolves the visible composer match."""
    return (
        f"Array.from(document.querySelectorAll({selector_expression})).find("
        "el => el.getClientRects().length && getComputedStyle(el).visibility === 'visible')"
    )
