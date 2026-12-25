"""PII masking for prompts and traces (NFR Security & Privacy, FR-20)."""

from __future__ import annotations

import re

_RULES = [
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"), "[EMAIL]"),
    (re.compile(r"\b(?:\d[ -]?){13,19}\b"), "[CARD]"),
    (re.compile(r"(?:\+?\d{1,3}[ .-]?)?\(?\b\d{3}\)?[ .-]?\d{3}[ .-]?\d{4}\b"), "[PHONE]"),
    (re.compile(r"\b\d{1,5}\s+\w+(\s\w+)?\s+(street|st|avenue|ave|road|rd|lane|ln|drive|dr|blvd)\b", re.IGNORECASE), "[ADDRESS]"),
]


def mask(text: str) -> str:
    if not text:
        return text
    for pattern, token in _RULES:
        text = pattern.sub(token, text)
    return text


def mask_obj(obj):
    """Recursively mask strings inside dicts/lists (for trace attributes and prompt payloads)."""
    if isinstance(obj, str):
        return mask(obj)
    if isinstance(obj, dict):
        return {k: (v if k.endswith("_id") else mask_obj(v)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [mask_obj(v) for v in obj]
    return obj
