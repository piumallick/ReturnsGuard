"""Composite confidence (FR-12). The threshold lives in policy config; the weights are fitted.

score = sum(weight[k] * part[k]), weights >= 0 and summing to 1, so the score stays in [0, 1].
The weights come from confidence_weights.json, written by `python -m evals.calibrate` from a live
eval run on the golden set: they are chosen so the score tracks the share of proposals that match
the expected answer (lowest Brier score). DEFAULT_WEIGHTS is only the fallback when no fit exists.
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

from returnguard.models import Decision

DEFAULT_WEIGHTS = {"evidence": 0.30, "validation": 0.30, "consistency": 0.25, "self_rating": 0.15}
WEIGHTS_FILE = Path(__file__).with_name("confidence_weights.json")
REQUIRED_SOURCES = ("order", "charge", "history", "policy", "risk")

# Two refund amounts for a line "agree" when within this distance of each other.
AMOUNT_TOLERANCE_ABS = 1.00      # dollars
AMOUNT_TOLERANCE_REL = 0.05      # share of the line's maximum refundable amount
# Beyond the tolerance, agreement falls linearly and reaches 0 at this share of the line's maximum.
AMOUNT_ZERO_AT_REL = 0.50


@lru_cache(maxsize=1)
def load_weights() -> dict[str, float]:
    try:
        w = json.loads(WEIGHTS_FILE.read_text(encoding="utf-8"))["weights"]
        if set(w) == set(DEFAULT_WEIGHTS) and all(v >= 0 for v in w.values()) and abs(sum(w.values()) - 1) < 1e-6:
            return {k: float(v) for k, v in w.items()}
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return dict(DEFAULT_WEIGHTS)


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


def line_agreement(amount: float, vote_amount: float, max_refundable: float) -> float:
    """1.0 when the two refund amounts are within tolerance, falling to 0 as they move apart.
    Compares money, not labels: "partial $50" vs "partial $20" disagree, "full $50" vs "partial $49.60" agree."""
    scale = max(float(max_refundable), 0.01)
    diff = abs(float(amount) - float(vote_amount))
    if diff <= max(AMOUNT_TOLERANCE_ABS, AMOUNT_TOLERANCE_REL * scale):
        return 1.0
    return max(0.0, 1.0 - diff / (AMOUNT_ZERO_AT_REL * scale))


def consistency(decision: Decision, votes: list[dict[str, dict]], max_refundable: dict[str, float]) -> float:
    """Average agreement between the decision and independent re-samples, over every (vote, line).
    Each vote maps return_line_id -> {"resolution", "refund_amount"}; a line the vote left out scores 0."""
    if not votes:
        return 0.5
    scores = []
    for vote in votes:
        for line in decision.lines:
            v = vote.get(line.return_line_id)
            if v is None:
                scores.append(0.0)
                continue
            mx = max_refundable.get(line.return_line_id, line.refund_amount)
            scores.append(line_agreement(line.refund_amount, v["refund_amount"], mx))
    return sum(scores) / len(scores) if scores else 0.5


def validation_score(validation_attempts: int) -> float:
    return {0: 1.0, 1: 0.6}.get(validation_attempts, 0.0)


def score_parts(parts: dict[str, float], weights: dict[str, float] | None = None) -> float:
    w = weights or load_weights()
    return round(sum(w[k] * parts[k] for k in w), 3)


def composite(*, evidence_score: float, validation_attempts: int, consistency_score: float,
              self_rating: float) -> tuple[float, dict]:
    parts = {"evidence": round(evidence_score, 3), "validation": validation_score(validation_attempts),
             "consistency": round(consistency_score, 3), "self_rating": round(self_rating, 3)}
    return score_parts(parts), parts


def composite_v4(*, evidence_score: float, consistency_score: float, validation_passed: bool,
                 weights: dict[str, float]) -> tuple[float, dict]:
    """Policy v4 (FR-12): evidence completeness and agreement only, scored only after validation passes.
    The AI's own rating and the number of validation attempts play no part. Weights come from the policy file."""
    parts = {"evidence_completeness": round(evidence_score, 3), "agreement": round(consistency_score, 3)}
    if not validation_passed:
        return 0.0, parts
    return round(sum(weights[k] * parts[k] for k in weights), 3), parts
