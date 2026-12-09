"""Fit the confidence weights on a live golden-set run, so a score of 0.75 means roughly a 75% chance
that the AI's proposal matches the expected answer.

    python -m evals.calibrate evals/scorecard_live.records.jsonl            # report only
    python -m evals.calibrate evals/scorecard_live.records.jsonl --write    # also save the weights

Inputs: the per-case records evals/run.py writes, plus each case's confidence parts from the audit log
(the "confidence_gate" event). Only Tier 2 cases are used: that is the only tier where the score decides
the route (Tier 1 is decided by rules, Tier 3 always goes to a person).

Method: search every weight combination on a 0.05 grid (weights >= 0, summing to 1, so the score stays
in [0, 1]) and keep the one with the lowest Brier score, mean((score - correct)^2). 5-fold
cross-validation reports how the fit does on cases it was not fitted on. Writes
src/returnguard/guardrails/confidence_weights.json (with --write) and evals/calibration.md.
"""

from __future__ import annotations

import argparse
import json
import random
import statistics
import sys
from datetime import UTC, datetime
from itertools import product
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from evals.metrics import _match  # noqa: E402
from returnguard.config import get_settings  # noqa: E402
from returnguard.guardrails import confidence  # noqa: E402
from returnguard.policy.loader import load_policy  # noqa: E402

PARTS = list(confidence.DEFAULT_WEIGHTS)
STEP = 20  # 1 / 0.05
BINS = [(0.0, 0.5), (0.5, 0.6), (0.6, 0.7), (0.7, 0.75), (0.75, 0.8), (0.8, 0.9), (0.9, 1.01)]


def grid() -> list[dict[str, float]]:
    out = []
    for a, b, c in product(range(STEP + 1), repeat=3):
        d = STEP - a - b - c
        if d >= 0:
            out.append(dict(zip(PARTS, (a / STEP, b / STEP, c / STEP, d / STEP), strict=True)))
    return out


def brier(rows: list[dict], w: dict[str, float]) -> float:
    return statistics.mean((confidence.score_parts(r["parts"], w) - r["correct"]) ** 2 for r in rows)


def fit(rows: list[dict], candidates: list[dict]) -> dict[str, float]:
    # Ties (common on a coarse grid) go to the candidate closest to the defaults, so the fit stays stable.
    return min(candidates, key=lambda w: (round(brier(rows, w), 6),
                                          sum(abs(w[k] - confidence.DEFAULT_WEIGHTS[k]) for k in PARTS)))


def cross_validate(rows: list[dict], candidates: list[dict], k: int = 5, seed: int = 7) -> float:
    idx = list(range(len(rows)))
    random.Random(seed).shuffle(idx)
    folds = [idx[i::k] for i in range(k)]
    errs = []
    for f in folds:
        held = set(f)
        test = [rows[i] for i in f]
        train = [rows[i] for i in idx if i not in held]
        if test and train:
            w = fit(train, candidates)
            errs += [(confidence.score_parts(r["parts"], w) - r["correct"]) ** 2 for r in test]
    return statistics.mean(errs)


def correlation(xs: list[float], ys: list[float]) -> float | None:
    if len(set(xs)) < 2 or len(set(ys)) < 2:
        return None
    return statistics.correlation(xs, ys)


def reliability(rows: list[dict], w: dict[str, float]) -> list[str]:
    out = ["| Score | Cases | Proposals correct |", "| --- | --- | --- |"]
    for lo, hi in BINS:
        b = [r for r in rows if lo <= confidence.score_parts(r["parts"], w) < hi]
        acc = f"{sum(r['correct'] for r in b) / len(b):.0%}" if b else "-"
        out.append(f"| {lo:.2f}-{min(hi, 1):.2f} | {len(b)} | {acc} |")
    return out


def at_threshold(rows: list[dict], w: dict[str, float], t: float) -> str:
    above = [r for r in rows if confidence.score_parts(r["parts"], w) >= t]
    if not above:
        return f"no case scores {t} or more"
    acc = sum(r["correct"] for r in above) / len(above)
    return f"{len(above)}/{len(rows)} cases pass {t} ({len(above) / len(rows):.0%}); {acc:.0%} of those are correct"


def load_rows(paths: list[str]) -> list[dict]:
    records = [json.loads(line) for p in paths
               for line in Path(p).read_text(encoding="utf-8").splitlines() if line.strip()]
    records = [r for r in records if r.get("tier") == 2 and r.get("decision") and r.get("case_id")]
    with psycopg.connect(get_settings().database_url, row_factory=dict_row) as c:
        cur = c.execute("""SELECT DISTINCT ON (case_id) case_id, detail FROM audit_log
                            WHERE event = 'confidence_gate' AND case_id = ANY(%s)
                            ORDER BY case_id, seq DESC""", ([r["case_id"] for r in records],))
        parts = {row["case_id"]: row["detail"]["parts"] for row in cur.fetchall()}
    return [{"case_id": r["case_id"], "parts": parts[r["case_id"]], "correct": int(_match(r["label"], r["decision"]))}
            for r in records if r["case_id"] in parts]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("records", nargs="+", help="*.records.jsonl files from evals/run.py (LLM_MODE=live)")
    ap.add_argument("--write", action="store_true", help="save the fitted weights")
    ap.add_argument("--report", default=str(ROOT / "evals/calibration.md"))
    a = ap.parse_args()

    rows = load_rows(a.records)
    if len(rows) < 30:
        sys.exit(f"only {len(rows)} usable Tier 2 cases; need at least 30 to fit")
    threshold = load_policy()["confidence_threshold"]
    candidates = grid()
    fitted = fit(rows, candidates)
    default = confidence.DEFAULT_WEIGHTS
    cv = cross_validate(rows, candidates)
    base_rate = statistics.mean(r["correct"] for r in rows)
    corr = {k: correlation([r["parts"][k] for r in rows], [r["correct"] for r in rows]) for k in PARTS}

    def fmt(w):
        return ", ".join(f"{k} {w[k]:.2f}" for k in PARTS)

    report = [
        "# Confidence calibration", "",
        (f"Fitted {datetime.now(UTC):%Y-%m-%d} on {len(rows)} Tier 2 cases from {', '.join(map(str, a.records))}. "
         f"{base_rate:.0%} of the AI's proposals matched the expected answer."), "",
        "| Weights | Brier score (lower is better) |", "| --- | --- |",
        f"| Before: {fmt(default)} | {brier(rows, default):.4f} |",
        f"| Fitted: {fmt(fitted)} | {brier(rows, fitted):.4f} (cross-validated: {cv:.4f}) |",
        f"| Constant {base_rate:.2f} for every case (no signal) | {statistics.mean((base_rate - r['correct']) ** 2 for r in rows):.4f} |",
        "", "## How each part relates to being correct", "",
        "| Part | Correlation with a correct proposal | Spread of values |", "| --- | --- | --- |",
        *[f"| {k} | {'n/a (always the same value)' if corr[k] is None else f'{corr[k]:+.2f}'} | "
          f"{min(r['parts'][k] for r in rows):.2f}-{max(r['parts'][k] for r in rows):.2f} |" for k in PARTS],
        "", "## Does the score mean what it says? (fitted weights)", "", *reliability(rows, fitted), "",
        f"At the {threshold} threshold, before: {at_threshold(rows, default, threshold)}.",
        f"At the {threshold} threshold, fitted: {at_threshold(rows, fitted, threshold)}.", "",
    ]
    Path(a.report).write_text("\n".join(report), encoding="utf-8")
    print("\n".join(report))
    if a.write:
        confidence.WEIGHTS_FILE.write_text(json.dumps({
            "weights": fitted, "fitted_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "fitted_on": [Path(p).name for p in a.records], "cases": len(rows),
            "brier": round(brier(rows, fitted), 4), "brier_cross_validated": round(cv, 4),
            "brier_default_weights": round(brier(rows, default), 4)}, indent=2) + "\n", encoding="utf-8")
        print(f"\nsaved {confidence.WEIGHTS_FILE}")


if __name__ == "__main__":
    main()
