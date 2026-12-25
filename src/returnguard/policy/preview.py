"""What a stored case would get under each policy version: a dry run of the policy engine on the
evidence the case already gathered. Read-only; nothing is decided or written."""

from __future__ import annotations

from returnguard.models import ClaimIn
from returnguard.policy import engine
from returnguard.policy.loader import load_policy, policy_versions


def preview(case_id: str, claim: dict, evidence: list[dict], versions: list[str] | None = None) -> dict:
    """claim: the stored claim (return_case.claim). evidence: rows with evidence_id, source, payload.
    Returns per-version, per-line limits: window, restocking fee, maximum refund and (v2+) partial amount."""
    c = ClaimIn.model_validate(claim)
    by_source = {e["source"]: e.get("payload") for e in evidence if e["source"] in ("order", "charge")}
    order, charge = by_source.get("order"), by_source.get("charge")
    if not order or not charge:
        return {"case_id": case_id, "error": "order or payment evidence is missing, so the engine cannot run"}
    inspections = {e["payload"]["return_line_id"]: e["payload"] for e in evidence
                   if e["source"] == "inspection" and e.get("payload")}
    lines = [{"return_line_id": f"{case_id}-R{n}", "line_id": ln.line_id, "qty": ln.qty,
              "reason_code": ln.reason_code.value if ln.reason_code else c.reason.value}
             for n, ln in enumerate(c.lines, start=1)]
    out = {"case_id": case_id, "claim_reason": c.reason.value, "versions": {}}
    for v in versions or policy_versions():
        try:
            r = engine.evaluate(claim_reason=c.reason.value, claim_lines=lines, case_id=case_id, order=order,
                                charge=charge, inspections=inspections, rules=load_policy(v),
                                requested_at=c.requested_at)
        except (ValueError, FileNotFoundError) as exc:
            out["versions"][v] = {"error": str(exc)}
            continue
        out["versions"][v] = {
            "total_max_refundable": r.total_max_refundable,
            "unambiguous": r.unambiguous,
            "lines": [{"return_line_id": ln.return_line_id, "category": ln.category, "condition": ln.condition,
                       "within_window": ln.within_window, "restocking_fee": ln.restocking_fee,
                       "max_refundable": ln.max_refundable, "partial_refund_amount": ln.partial_refund_amount,
                       "objective_deny_code": ln.objective_deny_code} for ln in r.lines]}
    return out
