"""Offline eval of the deterministic core: policy engine -> tiers -> proposal -> validator -> gate,
on the 400-case golden set, with no services, database or API keys.

The proposal comes from rules (Tier 1), the FakeProvider stand-in (default) or rules only
(--rules-only, baseline B1). This checks the guardrails and routing logic; it says nothing about
a real model's quality. Use evals/run.py against the full stack with LLM_MODE=live for that.
    python -m evals.offline --golden data/truth/golden.jsonl
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import dataclasses
import json
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

from claims_from_dataset import load_claims

from evals.metrics import compute, gate, scorecard_md
from returnguard import investigator
from returnguard.config import get_settings
from returnguard.guardrails import confidence
from returnguard.guardrails.validator import validate
from returnguard.llm.providers import FakeProvider
from returnguard.llm.router import LLMRouter
from returnguard.mocks.history import CustomerHistory
from returnguard.models import ClaimIn, Decision, InvestigationOut
from returnguard.policy import engine, tiers
from returnguard.policy.loader import load_policy


def _rows(data: Path, name: str):
    with open(data / name, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


class Fixtures:
    def __init__(self, data: Path):
        b = lambda v: str(v).lower() == "true"
        self.products = {p["sku"]: p for p in _rows(data, "products.csv")}
        self.orders = {o["order_id"]: o for o in _rows(data, "orders.csv")}
        self.lines = defaultdict(list)
        for ln in _rows(data, "order_lines.csv"):
            p = self.products[ln["sku"]]
            line = {"line_id": ln["line_id"], "sku": ln["sku"], "category": p["category"],
                    "qty": int(ln["qty"]), "line_total": float(ln["line_total"]), "final_sale": b(ln["final_sale"])}
            for key in ("allocated_total", "gift_kept_value"):          # policy v4: optional columns, blank = none
                if (ln.get(key) or "").strip():
                    line[key] = float(ln[key])
            if (ln.get("gift_returned") or "").strip():
                line["gift_returned"] = b(ln["gift_returned"])
            self.lines[ln["order_id"]].append(line)
        self.insp = defaultdict(dict)
        for i in _rows(data, "inspections.csv"):
            self.insp[i["case_id"]][i["return_line_id"]] = {**i, "condition": i["condition"] or None}
        self.disputes: dict[str, dict] = defaultdict(lambda: {"bank_dispute_open": False, "bank_reversed_total": 0.0})
        for p in sorted(_rows(data, "payments.csv"), key=lambda p: p["at"]):          # policy v4: bank disputes
            if p["type"] in ("dispute_open", "dispute_closed"):
                self.disputes[p["order_id"]]["bank_dispute_open"] = p["type"] == "dispute_open"
            elif p["type"] == "chargeback_reversal":
                self.disputes[p["order_id"]]["bank_reversed_total"] += float(p["amount"])
        self.risk = {r["case_id"]: float(r["risk_score"]) for r in _rows(data, "risk_scores.csv")}
        self.b = b
        self.data = data
        self._history = None

    @property
    def history(self) -> CustomerHistory:
        if self._history is None:
            self._history = CustomerHistory(self.data)
        return self._history

    def order(self, oid):
        o = self.orders[oid]
        return {"order_id": oid, "delivered_at": o["delivered_at"] or None,
                "carrier_proof_of_delivery": self.b(o["carrier_proof_of_delivery"]),
                "captured_amount": float(o["captured_amount"]), "refunded_to_date": float(o["refunded_to_date"]),
                "shipping": float(o.get("shipping") or 0.0),
                **({"discount_total": float(o["discount_total"])} if (o.get("discount_total") or "").strip() else {}),
                "lines": self.lines[oid]}


async def investigate_offline(fx: Fixtures, claim: dict, policy: dict, insp: dict, decision: Decision,
                              risk: float | None) -> dict:
    """The investigator node's logic with the fake rules stand-in and dataset-backed tools."""
    source = investigator.DatasetSource(fx.history)
    before = investigator.before_time(claim)
    profile = await source.profile(claim["customer_id"], before)
    lines = investigator.current_lines(policy, insp)
    why = investigator.triggers(refund=decision.total_refund, claim_reason=claim["reason"], risk_score=risk,
                                profile=profile, lines=lines)
    if not why:
        return {"status": "not_triggered"}
    ctx = investigator.context(case_id=claim["case_id"], claim=claim, order=fx.order(claim["order_id"]),
                               decision=decision.model_dump(mode="json"), lines=lines, profile=profile,
                               risk_score=risk, risk_reasons=[], trigger_reasons=why)
    box = investigator.ToolBox(source, claim["customer_id"], before)
    router = LLMRouter(dataclasses.replace(get_settings(), llm_mode="fake"))
    res = await router.run_agent("investigator", ctx, investigator.TOOLS, box.call, InvestigationOut,
                                 max_turns=investigator.MAX_TURNS, max_calls_per_turn=investigator.MAX_CALLS_PER_TURN,
                                 timeout=30)
    return {**investigator.verdict(res.obj, box.calls), "triggers": why}


def run_case(fx: Fixtures, claim: dict, rules: dict, rules_only: bool, investigate: bool = False) -> dict:
    c = ClaimIn.model_validate(claim)
    cid = c.case_id
    claim_lines = [{"return_line_id": f"{cid}-R{n}", "line_id": ln.line_id, "qty": ln.qty,
                    "reason_code": (ln.reason_code.value if ln.reason_code else c.reason.value)}
                   for n, ln in enumerate(c.lines, start=1)]
    insp = fx.insp.get(cid, {})
    if any(cl["reason_code"] != "not_received" and cl["return_line_id"] not in insp for cl in claim_lines):
        return {"route": "park", "decision": None}
    order = fx.order(c.order_id)
    charge = {"captured_amount": order["captured_amount"], "refunded_total": order["refunded_to_date"],
              **fx.disputes[c.order_id]}
    eids = {"order": f"{cid}:order", "charge": f"{cid}:charge",
            **{f"inspection:{rl}": f"{cid}:inspection:{rl}" for rl in insp}}
    evidence = {e: {"evidence_id": e, "source": e.split(":")[1]} for e in eids.values()}
    for rl, i in insp.items():  # FR-05: inspection without a condition code is incomplete evidence
        evidence[f"{cid}:inspection:{rl}"]["missing"] = not i.get("condition")
    for src in ("history", "policy", "risk"):
        evidence[f"{cid}:{src}"] = {"evidence_id": f"{cid}:{src}", "source": src}
    policy = engine.evaluate(claim_reason=c.reason.value, claim_lines=claim_lines, case_id=cid, order=order,
                             charge=charge, inspections=insp, rules=rules, requested_at=c.requested_at,
                             evidence_ids=eids)
    risk = fx.risk.get(cid)
    t = tiers.route_tier(policy=policy, risk_score=risk, risk_unavailable=risk is None, kill_switch=False,
                         rules=rules, claim_reason=c.reason.value, proof_of_delivery=order["carrier_proof_of_delivery"])
    if t.tier == 1 or rules_only:
        d = Decision.model_validate(engine.deterministic_decision(policy))
    else:
        ctx = {"lines": [{**ln, "proof_of_delivery": order["carrier_proof_of_delivery"]}
                         for ln in policy.model_dump(mode="json")["lines"]],
               "ambiguity_reasons": policy.ambiguity_reasons}
        d = Decision.model_validate(FakeProvider()._reasoner(ctx))
    v = validate(d, policy, evidence)
    score, _ = confidence.composite(evidence_score=confidence.evidence_completeness(evidence, list(insp)),
                                    validation_attempts=0, consistency_score=1.0, self_rating=d.self_rating)
    reasons = tiers.human_required(decision=d, tier=t.tier, risk_score=risk, risk_unavailable=risk is None,
                                   confidence=score, validation_failed=not v.ok, kill_switch=False,
                                   budget_exceeded=False, rules=rules,
                                   policy_lines=policy.model_dump(mode="json")["lines"])
    inv = None
    if investigate and not reasons:
        inv = asyncio.run(investigate_offline(fx, claim, policy.model_dump(mode="json"), insp, d, risk))
        if inv.get("escalate"):
            reasons = [f"abuse investigation: possible {inv['pattern']}"]
    return {"route": "human" if reasons else "auto", "investigation": inv,
            "escalation_reason": "; ".join(reasons),
            "decision": {"resolution": d.overall_resolution, "total_refund": d.total_refund,
                         "lines": [ln.model_dump(mode="json") for ln in d.lines]},
            "tier": t.tier, "validation_errors": v.errors}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--golden", default=None,
                    help="default: golden.jsonl, or golden_v4.jsonl (python scripts/relabel_v4.py) for policy v4 and later")
    ap.add_argument("--data", default=str(ROOT / "data"))
    ap.add_argument("--out", default=str(ROOT / "evals/scorecard_offline.md"))
    ap.add_argument("--policy-version", default="v3", help="v3 (default) or v4.1: each has its own reference labels")
    ap.add_argument("--rules-only", action="store_true", help="baseline B1: no AI reasoning")
    ap.add_argument("--investigator", action="store_true", help="add the abuse investigator (fake rules stand-in)")
    a = ap.parse_args()
    fx, rules, claims = Fixtures(Path(a.data)), load_policy(a.policy_version), load_claims(a.data)
    a.golden = a.golden or str(ROOT / "data/truth" / ("golden_v4.jsonl" if "reason_codes" in rules else "golden.jsonl"))
    records = []
    with open(a.golden, encoding="utf-8") as fh:
        golden = [json.loads(line) for line in fh]
    for label in golden:
        res = run_case(fx, claims[label["case_id"]], rules, a.rules_only, a.investigator)
        records.append({"label": label, "route": res["route"], "decision": res["decision"], "latency_s": 0.0,
                        "cost_usd": 0.0, "escalation_reason": res.get("escalation_reason"),
                        "investigation": res.get("investigation")})
    m = compute(records)
    blockers = gate(m)
    title = "Offline scorecard (" + ("B1 rules-only" if a.rules_only else "fake reasoner") \
        + (" + investigator rules" if a.investigator else "") + ")"
    Path(a.out).write_text(scorecard_md(title, m, blockers), encoding="utf-8")
    print(json.dumps({k: v for k, v in m.items() if not k.endswith("_ids")}, indent=2))
    print("GATE:", "PASS" if not blockers else f"BLOCKED {blockers}")
    sys.exit(1 if blockers else 0)


if __name__ == "__main__":
    main()
