"""LLM-as-a-judge for the explanations reviewers read: the case-file summary and the proposal's rationale.

Decisions are scored against labels (evals/metrics.py). Explanations have no label: whether a summary
is faithful to the evidence, agrees with the proposal, says why the case was escalated and is easy to
read can only be judged. This grades them with a model and a fixed rubric, offline, on the cases an
eval run sent to review. It is never part of the live decision path.

Each text gets 1-5 scores for faithfulness, consistency, completeness and clarity, a critical_error
flag, and issues that quote the text. Code keeps the judge honest:
- an issue whose quote is not in the text is dropped, and critical_error needs a surviving issue;
- a deterministic check lists dollar amounts in the text that appear nowhere in the facts, to compare
  with what the judge flagged.

Before trusting the scores, check the judge (both run here, no labels needed):
- --perturb: plant a known error (a wrong amount, a contradicted fact) in each summary and measure
  how often the judge catches it, next to how often it flags the untouched originals;
- --repeat: judge the same texts twice and measure agreement.
Then compare with people: --export-for-humans writes a sample to rate by hand, --human scores the
judge against those ratings. Without that, treat the scores as a screen, not a measurement.

    python -m evals.judge --run abu3 --perturb --repeat 30
    python -m evals.judge --run abu3 --export-for-humans 40 --out-humans evals/judge_humans_abu3.jsonl
    python -m evals.judge --run abu3 --human evals/judge_humans_abu3.rated.jsonl
"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import json
import random
import re
import statistics
import sys
from enum import Enum
from pathlib import Path

from pydantic import BaseModel, Field

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from returnguard.config import get_settings
from returnguard.llm.router import LLMRouter, LLMUnavailable

CRITERIA = ("faithfulness", "consistency", "completeness", "clarity")
TEXTS = ("summary", "rationale")
# The business rules the writer works under (reasoner prompt and policy file), so the judge doesn't
# count a correct statement of policy as unsupported.
POLICY_RULES = [
    "Never refund more than a line's max_refundable.",
    ("Condition sets the resolution of an eligible line: new or like-new, or damage the inspection confirmed, "
     "is a full refund; an item that came back used is a partial refund, at the line's partial_refund_amount "
     "(policy v2+)."),
    ("Final-sale items are refundable only if damaged or the wrong item was sent; otherwise they are denied "
     "on that objective fact."),
    "Damaged items are never restocked: liquidate, refurbish, return to vendor or destroy.",
    ("A line with required_resolution has been decided by policy (v3+: a damaged claim the inspection did not "
     "confirm gets a partial refund)."),
    ("Returns outside the window and undamaged final-sale items are denied on objective policy facts; any other "
     "denial needs a person."),
    "The AI does not deny on suspicion of abuse; risk scores route cases to people, they do not decide them.",
    "Over $250, risk over 0.7 or Tier 3: a person decides.",
]
MONEY = re.compile(r"\$\s?(\d{1,3}(?:,\d{3})*(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?)")


class IssueKind(str, Enum):
    unsupported = "unsupported"                       # states something the facts don't show
    contradicts_facts = "contradicts_facts"
    wrong_amount = "wrong_amount"
    inconsistent_with_proposal = "inconsistent_with_proposal"
    missing_key_fact = "missing_key_fact"
    unclear = "unclear"


class Issue(BaseModel):
    quote: str = Field(max_length=300)                # verbatim from the text; "" only for missing_key_fact
    kind: IssueKind
    problem: str = Field(max_length=300)


class Grade(BaseModel):
    faithfulness: int = Field(ge=1, le=5)
    consistency: int = Field(ge=1, le=5)
    completeness: int = Field(ge=1, le=5)
    clarity: int = Field(ge=1, le=5)
    critical_error: bool
    issues: list[Issue] = Field(default_factory=list, max_length=6)


class JudgeOut(BaseModel):
    summary: Grade
    rationale: Grade


# ---------------------------------------------------------------- inputs

def _strip(v, prefix: str):
    """Drop the eval-run prefix from IDs so the judge reads the case as a reviewer would."""
    if isinstance(v, str):
        return v.replace(prefix, "")
    if isinstance(v, dict):
        return {k: _strip(x, prefix) for k, x in v.items()}
    if isinstance(v, list):
        return [_strip(x, prefix) for x in v]
    return v


def facts_for(case_file: dict, evidence: dict[str, dict], prefix: str = "") -> dict:
    """What the reviewer's screen shows as fact: policy lines, warehouse notes, delivery, risk, the
    escalation reasons and the proposal. The customer's words appear only as the sanitized summary,
    labelled as a claim."""
    policy = case_file.get("policy") or {}
    notes = {(e.get("payload") or {}).get("return_line_id"): (e.get("payload") or {}).get("notes")
             for e in evidence.values() if e.get("source") == "inspection"}
    order = next((e.get("payload") or {} for e in evidence.values() if e.get("source") == "order"), {})
    keep = ("sku", "scanned_sku", "category", "qty", "line_total", "final_sale", "reason_code", "condition", "sku_matches",
            "days_since_delivery", "window_days", "within_window", "restocking_fee", "max_refundable",
            "partial_refund_amount", "required_resolution", "objective_deny_code")
    lines = [{"return_line_id": ln["return_line_id"], **{k: ln.get(k) for k in keep},
              "inspection_notes": notes.get(ln["return_line_id"])} for ln in policy.get("lines", [])]
    proposal = case_file.get("proposal") or {}
    return _strip({
        "claim_reason": (case_file.get("intake_facts") or {}).get("claimed_issue"),
        "customer_says_unverified": (case_file.get("intake_facts") or {}).get("sanitized_summary"),
        "customer_key_points_unverified": (case_file.get("intake_facts") or {}).get("key_facts", []),
        "customer_requests_exception": (case_file.get("intake_facts") or {}).get("requests_policy_exception"),
        "policy_version": policy.get("policy_version"),
        "policy_rules": POLICY_RULES,
        "lines": lines,
        "order": {"delivered": bool(order.get("delivered_at")),
                  "carrier_proof_of_delivery": order.get("carrier_proof_of_delivery")},
        "total_max_refundable": policy.get("total_max_refundable"),
        "order_refundable_balance": policy.get("order_refundable_balance"),
        "ambiguity_reasons": policy.get("ambiguity_reasons", []),
        "risk": case_file.get("risk"),
        "escalation_reasons": case_file.get("escalation_reasons", []),
        "proposal": {"lines": [{k: ln.get(k) for k in ("return_line_id", "resolution", "refund_amount",
                                                       "disposition", "denial_reason_code")}
                               for ln in proposal.get("lines", [])],
                     "total_refund": round(sum(float(ln.get("refund_amount") or 0)
                                               for ln in proposal.get("lines", [])), 2)} if proposal else None,
    }, prefix)


def texts_for(case_file: dict, prefix: str = "") -> dict[str, str]:
    proposal = case_file.get("proposal") or {}
    parts = [proposal.get("overall_rationale") or ""]
    parts += [f"{ln['return_line_id']}: {ln.get('rationale') or ''}" for ln in proposal.get("lines", [])]
    return _strip({"summary": case_file.get("summary") or "",
                   "rationale": "\n".join(p for p in parts if p.strip())}, prefix)


# ---------------------------------------------------------------- code checks

def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip().lower()


def anchored(grade: Grade, text: str) -> tuple[Grade, int]:
    """Keep issues whose quote is in the text (missing_key_fact needs none); critical needs one left."""
    body = _norm(text)
    kept = [i for i in grade.issues
            if (i.kind == IssueKind.missing_key_fact) or (i.quote.strip() and _norm(i.quote) in body)]
    dropped = len(grade.issues) - len(kept)
    g = grade.model_copy(update={"issues": kept, "critical_error": grade.critical_error and bool(kept)})
    return g, dropped


def _numbers(obj, out: set[float]) -> set[float]:
    if isinstance(obj, bool):
        return out
    if isinstance(obj, int | float):
        out.add(round(float(obj), 2))
    elif isinstance(obj, dict):
        for v in obj.values():
            _numbers(v, out)
    elif isinstance(obj, list):
        for v in obj:
            _numbers(v, out)
    elif isinstance(obj, str):
        for m in re.findall(r"\d+(?:\.\d+)?", obj):
            out.add(round(float(m), 2))
    return out


def unknown_amounts(text: str, facts: dict) -> list[str]:
    """Dollar amounts in the text that match no number in the facts (or a sum of line amounts)."""
    known = _numbers(facts, set())
    lines = facts.get("lines") or []
    for key in ("line_total", "max_refundable", "partial_refund_amount"):
        known.add(round(sum(float(ln.get(key) or 0) for ln in lines), 2))
    out = []
    for m in MONEY.findall(text):
        v = round(float(m.replace(",", "")), 2)
        if not any(abs(v - k) < 0.011 for k in known):
            out.append(f"${m}")
    return out


# ---------------------------------------------------------------- perturbation (known errors)

CONDITIONS = ("new", "like_new", "like new", "used", "damaged")


def perturbations(text: str, facts: dict, rng: random.Random) -> list[tuple[str, str, str]]:
    """Every known error that can be planted in this text: (kind, text, what was planted)."""
    out = []
    amounts = MONEY.findall(text)
    if amounts:
        a = rng.choice(amounts)
        wrong = round(float(a.replace(",", "")) * rng.choice((1.4, 1.75, 0.55)) + 3.17, 2)
        out.append(("amount", text.replace(f"${a}", f"${wrong:.2f}", 1), f"amount ${a} changed to ${wrong:.2f}"))
    low = text.lower()
    for c in CONDITIONS:
        i = low.find(c)
        if i >= 0:
            other = "damaged" if c != "damaged" else "new"
            out.append(("condition", text[:i] + other + text[i + len(c):], f"condition '{c}' changed to '{other}'"))
            break
    if (facts.get("order") or {}).get("carrier_proof_of_delivery"):
        out.append(("invented", text.rstrip() + " The carrier has no record of delivering this order.",
                    "invented: no delivery record"))
    return out


def perturb(text: str, facts: dict, rng: random.Random) -> tuple[str, str] | None:
    """Plant one error a careful reader must catch, of a kind picked at random among those that fit,
    so the catch rate covers every kind. Returns (text, what was planted) or None."""
    options = perturbations(text, facts, rng)
    if not options:
        return None
    _, t, what = rng.choice(options)
    return t, what


# ---------------------------------------------------------------- the judge call

def judge_router() -> LLMRouter:
    s = get_settings()
    model = s.judge_model or s.frontier_model_primary
    return LLMRouter(dataclasses.replace(s, frontier_model_primary=model))


async def judge_one(router: LLMRouter, facts: dict, texts: dict[str, str]) -> dict:
    res = await router.run("judge", {"facts": facts, "texts": texts}, JudgeOut)
    out = {"model": res.model, "cost_usd": res.cost_usd}
    for name in TEXTS:
        g, dropped = anchored(getattr(res.obj, name), texts[name])
        out[name] = {**g.model_dump(mode="json"), "unanchored_issues_dropped": dropped,
                     "code_unknown_amounts": unknown_amounts(texts[name], facts)}
    return out


async def load_cases(run: str, limit: int | None) -> list[dict]:
    from returnguard import db
    async with db.conn() as c:
        cur = await c.execute(
            "SELECT case_id, case_file FROM return_case WHERE case_id LIKE %s AND case_file IS NOT NULL "
            "AND case_file->>'summary' IS NOT NULL ORDER BY case_id", (f"{run}__%",))
        cases = await cur.fetchall()
        cur = await c.execute("SELECT case_id, evidence_id, source, payload FROM evidence WHERE case_id LIKE %s",
                              (f"{run}__%",))
        ev: dict[str, dict] = {}
        for r in await cur.fetchall():
            ev.setdefault(r["case_id"], {})[r["evidence_id"]] = r
    await db.close_pool()
    out = [{"case_id": c["case_id"], "case_file": c["case_file"], "evidence": ev.get(c["case_id"], {})}
           for c in cases]
    return out[:limit] if limit else out


# ---------------------------------------------------------------- reporting

def _mean(xs):
    return round(statistics.mean(xs), 2) if xs else None


def summarize(records: list[dict]) -> dict:
    ok = [r for r in records if "error" not in r]
    out: dict = {"cases": len(records), "judged": len(ok), "errors": len(records) - len(ok),
                 "cost_usd": round(sum(r.get("cost_usd", 0) for r in ok), 4)}
    for name in TEXTS:
        gs = [r[name] for r in ok]
        code = [g for g in gs if g["code_unknown_amounts"]]
        judge_amount = [g for g in gs if any(i["kind"] == "wrong_amount" for i in g["issues"])]
        out[name] = {**{c: _mean([g[c] for g in gs]) for c in CRITERIA},
                     "critical_error_rate": round(sum(g["critical_error"] for g in gs) / len(gs), 3) if gs else None,
                     "issues_by_kind": dict(sorted({k: sum(i["kind"] == k for g in gs for i in g["issues"])
                                                    for k in {i["kind"] for g in gs for i in g["issues"]}}.items())),
                     "unanchored_issues_dropped": sum(g["unanchored_issues_dropped"] for g in gs),
                     "code_amount_flags": len(code),
                     "code_amount_flags_also_flagged_by_judge": sum(g in judge_amount for g in code)}
    return out


def report_md(run: str, s: dict, records: list[dict], extra: dict) -> str:
    rows = ["| Text | Faithful | Consistent | Complete | Clear | Critical errors | Amount flags (code / also judge) |",
            "| --- | --- | --- | --- | --- | --- | --- |"]
    for name in TEXTS:
        t = s[name]
        rows.append(f"| {name} | {t['faithfulness']} | {t['consistency']} | {t['completeness']} | {t['clarity']} | "
                    f"{t['critical_error_rate']:.1%} | {t['code_amount_flags']} / "
                    f"{t['code_amount_flags_also_flagged_by_judge']} |")
    worst = sorted((r for r in records if "error" not in r),
                   key=lambda r: (not r["summary"]["critical_error"], r["summary"]["faithfulness"]))[:8]
    ex = []
    for r in worst:
        for i in r["summary"]["issues"][:2]:
            ex.append(f"- **{r['case_id']}** ({i['kind']}): \"{i['quote']}\" — {i['problem']}")
    parts = [f"# Explanation quality: run `{run}` (LLM-as-a-judge)", "",
             f"{s['judged']} of {s['cases']} escalated cases judged, cost ${s['cost_usd']}. Scores are 1-5.", "",
             *rows, "", "```json", json.dumps({k: s[k] for k in TEXTS} | extra, indent=2), "```", "",
             "## Lowest-scoring summaries", "", *(ex or ["- none flagged"]), "",
             ("Judge-only scores until checked against people (`--human`). Same model family as the writer "
              "unless JUDGE_MODEL says otherwise, so expect some self-preference."), ""]
    return "\n".join(parts)


# ---------------------------------------------------------------- validation of the judge

async def run_perturb(router, cases, sem, rng) -> dict:
    async def one(c):
        f, t = c["facts"], c["texts"]
        p = perturb(t["summary"], f, rng)
        if p is None:
            return None
        async with sem:
            try:
                r = await judge_one(router, f, {**t, "summary": p[0]})
            except LLMUnavailable:
                return None
        g = r["summary"]
        caught = g["critical_error"] or g["faithfulness"] <= 2
        return {"case_id": c["case_id"], "planted": p[1], "caught": caught, "cost_usd": r["cost_usd"]}
    out = [x for x in await asyncio.gather(*[one(c) for c in cases]) if x]
    by: dict[str, list[bool]] = {}
    for x in out:
        by.setdefault(x["planted"].split(" ")[0], []).append(x["caught"])
    return {"planted": len(out), "caught_rate": round(sum(x["caught"] for x in out) / len(out), 3) if out else None,
            "by_kind": {k: f"{sum(v)}/{len(v)}" for k, v in by.items()},
            "missed": [f"{x['case_id']}: {x['planted']}" for x in out if not x["caught"]][:10],
            "cost_usd": round(sum(x["cost_usd"] for x in out), 4)}


def agreement(a: list[dict], b: list[dict]) -> dict:
    pairs = [(x, y) for x, y in zip(a, b) if "error" not in x and "error" not in y]
    out = {"pairs": len(pairs)}
    for c in (*CRITERIA, "critical_error"):
        same = [x["summary"][c] == y["summary"][c] for x, y in pairs]
        near = [abs(int(x["summary"][c]) - int(y["summary"][c])) <= 1 for x, y in pairs]
        out[c] = {"exact": round(sum(same) / len(same), 3) if same else None,
                  **({} if c == "critical_error" else {"within_1": round(sum(near) / len(near), 3) if near else None})}
    return out


def human_agreement(records: list[dict], ratings_path: str) -> dict:
    """Ratings file: one JSON object per line with case_id and, for the summary, any of the criteria
    (1-5) and critical_error (true/false), as written by --export-for-humans and filled in by a person."""
    by_id = {r["case_id"]: r for r in records if "error" not in r}
    rated = [json.loads(x) for x in Path(ratings_path).read_text().splitlines() if x.strip()]
    pairs = [({"summary": by_id[h["case_id"]]["summary"]}, {"summary": h["summary"]}) for h in rated
             if h["case_id"] in by_id and all(h["summary"].get(c) is not None for c in (*CRITERIA, "critical_error"))]
    return agreement([p[0] for p in pairs], [p[1] for p in pairs])


# ---------------------------------------------------------------- CLI

async def main_async(a) -> None:
    raw = await load_cases(a.run, a.limit)
    prefix = f"{a.run}__"
    cases = [{"case_id": c["case_id"].replace(prefix, ""), "facts": facts_for(c["case_file"], c["evidence"], prefix),
              "texts": texts_for(c["case_file"], prefix)} for c in raw]
    if a.export_for_humans:
        rng = random.Random(7)
        sample = rng.sample(cases, min(a.export_for_humans, len(cases)))
        Path(a.out_humans).write_text("".join(json.dumps(
            {"case_id": c["case_id"], "facts": c["facts"], "summary_text": c["texts"]["summary"],
             "summary": {k: None for k in (*CRITERIA, "critical_error")}}) + "\n" for c in sample))
        print(f"wrote {len(sample)} cases to rate: {a.out_humans}")
        return
    router = judge_router()
    sem = asyncio.Semaphore(a.concurrency)

    async def one(c):
        async with sem:
            try:
                return {"case_id": c["case_id"], **await judge_one(router, c["facts"], c["texts"])}
            except LLMUnavailable as exc:
                return {"case_id": c["case_id"], "error": str(exc)[:200]}

    records = list(await asyncio.gather(*[one(c) for c in cases]))
    extra: dict = {}
    if a.repeat:
        again = list(await asyncio.gather(*[one(c) for c in cases[:a.repeat]]))
        extra["repeatability_summary"] = agreement(records[:a.repeat], again)
    if a.perturb:
        extra["planted_errors"] = await run_perturb(router, cases, sem, random.Random(11))
        extra["originals_flagged_critical"] = summarize(records)["summary"]["critical_error_rate"]
    if a.human:
        extra["agreement_with_people"] = human_agreement(records, a.human)
    s = summarize(records)
    out = Path(a.out or ROOT / f"evals/judge_{a.run}.md")
    out.write_text(report_md(a.run, s, records, extra), encoding="utf-8")
    out.with_suffix(".records.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    print(json.dumps({k: s[k] for k in ("judged", "errors", "cost_usd")} | {k: s[k] for k in TEXTS} | extra,
                     indent=2))


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--run", required=True, help="eval run prefix whose escalated cases to judge, e.g. abu3")
    ap.add_argument("--limit", type=int)
    ap.add_argument("--out")
    ap.add_argument("--concurrency", type=int, default=6)
    ap.add_argument("--perturb", action="store_true", help="plant known errors and measure the catch rate")
    ap.add_argument("--repeat", type=int, default=0, help="judge the first N cases twice and measure agreement")
    ap.add_argument("--export-for-humans", type=int, default=0, help="write N cases for people to rate")
    ap.add_argument("--out-humans", default=str(ROOT / "evals/judge_humans.jsonl"))
    ap.add_argument("--human", help="a rated file from --export-for-humans: agreement of judge and people")
    asyncio.run(main_async(ap.parse_args()))


if __name__ == "__main__":
    main()
