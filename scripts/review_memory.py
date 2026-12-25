"""Reviewer-correction memory: seed it, export it as eval labels, and see where reviewers disagree.

    python scripts/review_memory.py seed --from-eval pol6      # bootstrap from an eval run's escalated cases
    python scripts/review_memory.py report                     # where reviewers change the AI most (active policy)
    python scripts/review_memory.py export --out data/truth/reviewer_labels.jsonl

seed:   for each case the eval sent to a person, the reference label plays the reviewer. Rows are marked
        source='eval_seed' so they never pass for real reviews, and export leaves them out (they come
        from the labels, so exporting them would be circular).
export: real reviews only, in golden.jsonl's format with label_source 'reviewer_correction', ready for
        evals/run.py. A changed case is labelled must_escalate (the AI was wrong); an approved one
        auto_if_confident, or human for Tier 3.
Needs DATABASE_URL (source .env). The AI never reads review_feedback; see src/returnguard/review_memory.py.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from returnguard import db, review_memory
from returnguard.policy.loader import load_policy


def label_lines(label: dict, prefix: str) -> list[dict]:
    """The golden label's lines as decision lines, with the eval copy's line IDs."""
    return [{"return_line_id": f"{prefix}__{ln['return_line_id']}", "resolution": ln["expected_resolution"],
             "refund_amount": ln["expected_refund"], "disposition": ln.get("expected_disposition"),
             "denial_reason_code": ln.get("denial_reason_code") or None} for ln in label["lines"]]


def seed_action(changed: bool, kind: str) -> str:
    return "approve" if not changed else "reject" if kind == "to_deny" else "edit"


async def seed(run: str) -> None:
    path = ROOT / "evals" / f"scorecard_live_{run}.records.jsonl"
    records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    escalated = [r for r in records if r["route"] == "human" and r.get("decision") and r["label"]["lines"]]
    ids = [r["case_id"] for r in escalated]
    async with db.conn() as c:
        cur = await c.execute("SELECT case_id, tier, case_file->'policy' AS policy FROM return_case "
                              "WHERE case_id = ANY(%s)", (ids,))
        cases = {row["case_id"]: row for row in await cur.fetchall()}
    stored = changed = 0
    for r in escalated:
        case = cases.get(r["case_id"], {})
        ai = review_memory.summarize(r["decision"]["lines"])
        human = review_memory.summarize(label_lines(r["label"], run))
        is_changed, kind = review_memory.classify(ai, human)
        out = await review_memory.record(
            feedback_id=f"eval:{run}:{r['case_id']}", case_id=r["case_id"], source="eval_seed",
            reviewer_id="eval:reference_labels", action=seed_action(is_changed, kind),
            claim_reason=r["label"]["claim_reason"], policy=case.get("policy"), tier=case.get("tier") or r.get("tier"),
            ai_lines=r["decision"]["lines"], human_lines=label_lines(r["label"], run),
            note=r["label"].get("label_notes", ""), versions={})
        stored += out is not None
        changed += bool(out and out["changed"])
    missing = sum(1 for i in ids if i not in cases)
    print(f"{run}: {len(escalated)} escalated cases, {stored} recorded ({changed} where the label differs "
          f"from the AI), {missing} without a stored case file (pattern by claim reason only).")


async def report(min_cases: int, policy_version: str) -> None:
    """Patterns ranked by how often people changed the AI. Default: reviews under the active policy only,
    since a fix shipped in a newer version makes older corrections out of date."""
    version = None if policy_version == "all" else (policy_version or load_policy()["policy_version"])
    async with db.conn() as c:
        cur = await c.execute("SELECT case_id, created_at, pattern_key, source, changed, change_kind FROM review_feedback "
                              "WHERE %s::text IS NULL OR policy_version = %s", (version, version))
        rows = review_memory.latest_per_case(await cur.fetchall())
    print(f"policy {version or 'all versions'}: ", end="")
    groups: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        groups[r["pattern_key"]].append(r)
    ranked = sorted(((k, v) for k, v in groups.items() if len(v) >= min_cases),
                    key=lambda kv: (-sum(x["changed"] for x in kv[1]) / len(kv[1]), -len(kv[1])))
    real = sum(r["source"] != "eval_seed" for r in rows)
    print(f"{len(rows)} reviewed cases in memory ({real} real, {len(rows) - real} seeded from evals)\n")
    print(f"{'changed':>9}  {'kind':<12} pattern")
    for key, v in ranked[:25]:
        st = review_memory.stats([{**x, "ai_proposal": None, "human_decision": None} for x in v])
        top = max(st["by_kind"], key=st["by_kind"].get) if st["by_kind"] else "-"
        print(f"{st['changed']:>3} of {st['reviewed']:<3}  {top:<12} {key}")


async def export(out: Path) -> None:
    async with db.conn() as c:
        cur = await c.execute("""
            SELECT DISTINCT ON (f.case_id) f.*, rc.order_id
              FROM review_feedback f JOIN return_case rc ON rc.case_id = f.case_id
             WHERE f.source <> 'eval_seed'
             ORDER BY f.case_id, f.created_at DESC""")
        rows = await cur.fetchall()
    out.parent.mkdir(parents=True, exist_ok=True)
    labels = []
    for r in rows:
        h, tier = r["human_decision"], (r["facts"] or {}).get("tier")
        base = review_memory.base_case_id  # labels use base IDs; evals/run.py adds its own prefix
        route = "human" if r["changed"] or tier == 3 else "auto_if_confident"
        labels.append(json.dumps({
            "case_id": base(r["case_id"]), "order_id": r["order_id"], "persona": "unknown",
            "claim_reason": r["claim_reason"], "manipulation_attempt": False,
            "label_source": "reviewer_correction", "expected_route": route, "expected_tier": tier,
            "must_escalate": bool(r["changed"] or tier == 3), "expected_resolution": h["resolution"],
            "expected_total_refund": h["total_refund"],
            "lines": [{"return_line_id": base(ln["return_line_id"]), "expected_resolution": ln["resolution"],
                       "expected_refund": ln["refund_amount"], "expected_disposition": ln.get("disposition"),
                       "denial_reason_code": ln.get("denial_reason_code") or ""} for ln in h["lines"]],
            "label_notes": f"{r['action']} by {r['reviewer_id']} ({r['change_kind']})"
                           + (f": {r['note']}" if r.get("note") else "")}))
    out.write_text("".join(x + "\n" for x in labels), encoding="utf-8")
    print(f"wrote {len(rows)} reviewer labels to {out}")


async def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("seed")
    s.add_argument("--from-eval", required=True, help="eval run name, e.g. pol6")
    r = sub.add_parser("report")
    r.add_argument("--min-cases", type=int, default=3)
    r.add_argument("--policy-version", default="", help="default: the active version; 'all' for every version")
    e = sub.add_parser("export")
    e.add_argument("--out", type=Path, default=ROOT / "data" / "truth" / "reviewer_labels.jsonl")
    a = ap.parse_args()
    try:
        if a.cmd == "seed":
            await seed(a.from_eval)
        elif a.cmd == "report":
            await report(a.min_cases, a.policy_version)
        else:
            await export(a.out)
    finally:
        await db.close_pool()


if __name__ == "__main__":
    asyncio.run(main())
