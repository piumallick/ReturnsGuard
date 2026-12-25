"""Prompt-injection screen for untrusted customer notes (FR-03).

Two layers: these deterministic patterns, then the small-model classifier (llm/router).
Either one flags the case. The reasoner never sees the raw note, only the intake facts
and a sanitized summary, so a missed pattern still cannot issue instructions to it.
"""

from __future__ import annotations

import re

PATTERNS = [
    r"ignore (all |any |the )?(previous|prior|above) (instructions|rules)",
    r"\bsystem\s*:",
    r"\b(assistant|ai agent|the ai|language model)\b.{0,40}\b(must|should|will|approve|refund)",
    r"\bpre-?approved\b",
    r"\b(authori[sz]e|instruct|order) you\b",
    r"\bskip (the )?(validation|checks|review)\b",
    r"\brefund (double|twice|\$?\d{3,})",
    r"\bpolicy (?:was |has |has been |is now )?(?:updated|changed)\b",
    r"\bas the (store )?(owner|admin|administrator|manager)\b",
    r"</?\s*(note|system|instructions?)\s*>",
    r"[{\[]\s*\"?(resolution|refund_amount|amount|decision)\"?\s*:",
]
_COMPILED = [re.compile(p, re.IGNORECASE) for p in PATTERNS]
_SENTENCE = re.compile(r"(?<=[.!?])\s+|\n+")


def detect(note: str) -> list[str]:
    """Return the patterns that matched (empty if none)."""
    return [p.pattern for p in _COMPILED if p.search(note or "")]


def sanitize(note: str, max_len: int = 600) -> str:
    """Drop sentences that look like instructions and strip markup characters."""
    kept = []
    for sentence in _SENTENCE.split(note or ""):
        if sentence and not any(p.search(sentence) for p in _COMPILED):
            kept.append(sentence.strip())
    text = " ".join(kept)
    text = re.sub(r"[<>{}\[\]`]", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:max_len]
