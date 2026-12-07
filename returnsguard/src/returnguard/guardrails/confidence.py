"""Composite confidence (FR-12). Weights live here; the threshold lives in policy config."""

from __future__ import annotations

from returnguard.models import Decision

WEIGHTS = {"evidence": 0.30, "validation": 0.30, "consistency": 0.25, "self_rating": 0.15}
REQUIRED_SOURCES = ("order", "charge", "history", "policy", "risk")


def evidence_completeness(evidence: dict[str, dict], needs_inspection: list[str]) -> float:
    """Share of required evidence that is present and fresh."""
    by_source: dict[str, list[dict]] = {}
    for ev in evidence.values():
        by_source.setdefault(ev["source"], []).append(ev)
    required = list(REQUIRED_SOURCES) + [f"inspection:{rl}" for rl in needs_inspection]
    ok = 0
    for key in required:
        if key.startswith("inspection:"):
            items = [e for e in by_source.get("inspection", []) if e.get("evidence_id", "").endswith(key.split(":", 1)[1])]
        else:
            items = by_source.get(key, [])
        if items and not any(e.get("stale") or e.get("missing") for e in items):
            ok += 1
    return ok / len(required) if required else 1.0


def consistency(decision: Decision, votes: list[dict[str, str]]) -> float:
    """Agreement between the main decision and small-model re-samples, per line."""
    if not votes:
        return 0.5
    agree = total = 0
    for vote in votes:
        for line in decision.lines:
            total += 1
            agree += int(vote.get(line.return_line_id) == line.resolution.value)
    return agree / total if total else 0.5


def composite(*, evidence_score: float, validation_attempts: int, consistency_score: float,
              self_rating: float) -> tuple[float, dict]:
    validation_score = {0: 1.0, 1: 0.6}.get(validation_attempts, 0.0)
    parts = {"evidence": round(evidence_score, 3), "validation": validation_score,
             "consistency": round(consistency_score, 3), "self_rating": round(self_rating, 3)}
    score = sum(WEIGHTS[k] * v for k, v in parts.items())
    return round(score, 3), parts
