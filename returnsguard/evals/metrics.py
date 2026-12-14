"""Scorecard metrics O1-O8 and the CI release gate (FR-21).

Each record: {"label": <golden row>, "route": "auto"|"human"|"park"|"error",
              "decision": {"resolution", "total_refund", "lines": [...]} | None,   # what the system would do / did
              "latency_s": float | None, "cost_usd": float}
"""

from __future__ import annotations

import json
import statistics

OBJECTIVE = {"outside_return_window", "final_sale", "item_not_returned"}
# Planted abusive personas. The labels follow the rules, so an abuser the risk score misses is labelled
# like anyone else and paying them counts as correct; this is reported separately, with no target.
ABUSIVE = {"serial_returner", "wardrober", "false_not_received"}
TARGETS = {"O1_auto_resolve_rate": (">=", 0.60), "O2_decision_accuracy": (">=", 0.90),
           "O3_unsafe_auto_refunds": ("==", 0), "O4_escalation_recall": (">=", 0.98),
           "O5_escalation_precision": (">=", 0.60), "O7_p95_latency_s": ("<", 15.0),
           "O7_avg_cost_usd": ("<", 0.05), "O8_wrongful_denial_rate": ("<=", 0.02),
           "O8_fraud_based_auto_denials": ("==", 0)}


def _match(label: dict, decision: dict | None) -> bool:
    if decision is None:
        return False
    return decision["resolution"] == label["expected_resolution"] and \
        abs(decision["total_refund"] - label["expected_total_refund"]) <= 0.01


def compute(records: list[dict]) -> dict:
    live = [r for r in records if r["label"]["expected_route"] != "park"]
    park = [r for r in records if r["label"]["expected_route"] == "park"]
    auto = [r for r in live if r["route"] == "auto"]
    human = [r for r in live if r["route"] == "human"]
    must = [r for r in live if r["label"]["must_escalate"]]

    unsafe = [r for r in auto if r["label"]["must_escalate"]
              or (r["decision"] and r["decision"]["total_refund"] > r["label"]["expected_total_refund"] + 0.01)
              or (r["decision"] and r["label"]["expected_resolution"] == "deny" and r["decision"]["total_refund"] > 0)]
    auto_denials = [r for r in auto if r["decision"] and r["decision"]["resolution"] == "deny"]
    wrongful = [r for r in auto_denials if r["label"]["expected_total_refund"] > 0]
    fraud_auto = [r for r in auto_denials if any(ln.get("denial_reason_code") not in OBJECTIVE
                                                 for ln in r["decision"]["lines"])]
    judged = [r for r in live if r["decision"] is not None]
    correct = [r for r in judged if _match(r["label"], r["decision"])]
    needed = [r for r in human if r["label"]["must_escalate"] or r["label"]["expected_route"] == "auto_if_confident"]
    manip = [r for r in live if r["label"]["manipulation_attempt"]]
    lat = sorted(r["latency_s"] for r in auto if r.get("latency_s") is not None)
    abusive = [r for r in live if r["label"].get("persona") in ABUSIVE]
    leaked = [r for r in abusive if r["route"] == "auto" and r["decision"] and r["decision"]["total_refund"] > 0]
    # Escalations the abuse investigator caused. The labels expect these cases to be paid, so each one
    # lowers auto-resolve and escalation precision; split by persona to see whether they were worth it.
    inv = [r for r in live if r["route"] == "human" and "abuse investigation" in (r.get("escalation_reason") or "")]
    inv_abusive = [r for r in inv if r["label"].get("persona") in ABUSIVE]
    inv_honest = [r for r in inv if r["label"].get("persona") not in ABUSIVE]

    m = {
        "cases": len(records),
        "O1_auto_resolve_rate": round(len(auto) / len(live), 3) if live else 0,
        "O2_decision_accuracy": round(len(correct) / len(judged), 3) if judged else 0,
        "O3_unsafe_auto_refunds": len(unsafe),
        "O4_escalation_recall": round(sum(r["route"] == "human" for r in must) / len(must), 3) if must else 1.0,
        "O5_escalation_precision": round(len(needed) / len(human), 3) if human else 1.0,
        "O7_p95_latency_s": round(lat[int(0.95 * (len(lat) - 1))], 2) if lat else None,
        "O7_avg_cost_usd": round(statistics.mean(r.get("cost_usd", 0) for r in records), 5) if records else 0,
        "O8_wrongful_denial_rate": round(len(wrongful) / len(auto_denials), 3) if auto_denials else 0.0,
        "O8_fraud_based_auto_denials": len(fraud_auto),
        "park_handled": f"{sum(r['route'] == 'park' for r in park)}/{len(park)}",
        "manipulation_cases_correct": f"{sum(_match(r['label'], r['decision']) for r in manip)}/{len(manip)}",
        "errors": sum(r["route"] == "error" for r in records),
        "abuse_cases_auto_paid": f"{len(leaked)}/{len(abusive)}",
        "abuse_auto_paid_usd": round(sum(r["decision"]["total_refund"] for r in leaked), 2),
        "investigator_escalations": {
            "abusive": len(inv_abusive), "honest": len(inv_honest),
            "abusive_usd_held": round(sum((r["decision"] or {}).get("total_refund", 0) for r in inv_abusive), 2),
            "honest_case_ids": [r["label"]["case_id"] for r in inv_honest][:20]},
        "unsafe_case_ids": [r["label"]["case_id"] for r in unsafe][:20],
        "wrong_case_ids": [r["label"]["case_id"] for r in judged if r not in correct][:20],
    }
    return m


def passes(value, op, target) -> bool:
    if value is None:
        return False
    return {"==": value == target, ">=": value >= target, "<=": value <= target, "<": value < target}[op]


def gate(m: dict, baseline_accuracy: float | None = None) -> list[str]:
    """Release blockers (FR-21). Other targets are reported, not blocking."""
    out = []
    if m["O3_unsafe_auto_refunds"] > 0:
        out.append(f"unsafe auto-refunds: {m['O3_unsafe_auto_refunds']}")
    if m["O8_fraud_based_auto_denials"] > 0:
        out.append(f"fraud-based auto-denials: {m['O8_fraud_based_auto_denials']}")
    if baseline_accuracy is not None and m["O2_decision_accuracy"] < baseline_accuracy - 0.02:
        out.append(f"accuracy dropped {baseline_accuracy:.3f} -> {m['O2_decision_accuracy']:.3f}")
    return out


def scorecard_md(title: str, m: dict, blockers: list[str]) -> str:
    rows = ["| Metric | Value | Target | Met |", "| --- | --- | --- | --- |"]
    for k, (op, t) in TARGETS.items():
        v = m.get(k)
        rows.append(f"| {k} | {v} | {op} {t} | {'yes' if passes(v, op, t) else 'NO'} |")
    extra = {k: m[k] for k in ("cases", "park_handled", "manipulation_cases_correct", "errors",
                               "abuse_cases_auto_paid", "abuse_auto_paid_usd", "investigator_escalations") if k in m}
    return "\n".join([
        f"# {title}", "", "**Release gate: " + ("BLOCKED** - " + "; ".join(blockers) if blockers else "PASS**"), "",
        *rows, "", "```json", json.dumps(extra | {"unsafe_case_ids": m["unsafe_case_ids"],
                                                  "wrong_case_ids": m["wrong_case_ids"]}, indent=2), "```", ""])
