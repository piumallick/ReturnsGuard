"""Reviewer UI (Streamlit). Queue sorted by SLA, case file, approve / edit / reject, ops panel.

    streamlit run src/returnguard/review_ui/app.py
"""

from __future__ import annotations

import json
import os

import httpx
import streamlit as st

API = os.getenv("API_BASE_URL", "http://localhost:8000")
REVIEWER_KEY = os.getenv("REVIEWER_API_KEY", "dev-reviewer-key")
OPS_KEY = os.getenv("OPS_API_KEY", "dev-ops-key")

st.set_page_config(page_title="ReturnGuard review", layout="wide")


def api(method: str, path: str, key: str = REVIEWER_KEY, **kw):
    r = httpx.request(method, f"{API}{path}", headers={"X-API-Key": key}, timeout=10, **kw)
    r.raise_for_status()
    return r.json()


reviewer = st.sidebar.text_input("Reviewer ID", value=st.session_state.get("reviewer", "reviewer-1"))
st.session_state["reviewer"] = reviewer
page = st.sidebar.radio("Page", ["Review queue", "Ops"])

if page == "Ops":
    st.header("Operations")
    ks = api("GET", "/admin/kill-switch", OPS_KEY)["on"]
    st.metric("Kill switch", "ON: every case goes to a human" if ks else "off")
    if st.button("Turn kill switch " + ("off" if ks else "ON"), type="primary" if not ks else "secondary"):
        api("POST", "/admin/kill-switch", OPS_KEY, json={"on": not ks, "actor": reviewer})
        st.rerun()
    m = api("GET", "/metrics/summary", OPS_KEY)
    o = m["overall"]
    cols = st.columns(5)
    cols[0].metric("Cases", o["cases"])
    cols[1].metric("Auto-resolved", o["auto_resolved"])
    cols[2].metric("Awaiting review", o["awaiting_review"])
    cols[3].metric("Parked", o["parked"])
    cols[4].metric("Avg AI cost", f"${float(o['avg_cost_usd'] or 0):.4f}")
    st.subheader("Denials by customer segment (fairness monitor)")
    st.dataframe(m["denials_by_segment"], use_container_width=True)
    st.stop()

st.header("Review queue")
queue = api("GET", "/review/queue")
if not queue:
    st.info("Nothing awaiting review.")
    st.stop()

ids = [q["case_id"] for q in queue]
labels = {q["case_id"]: f"{q['case_id']}  ·  Tier {q['tier'] or '-'}  ·  due {str(q['sla_due'])[:16]}" for q in queue}
case_id = st.selectbox("Case (oldest first)", ids, format_func=lambda i: labels[i])
data = api("GET", f"/review/cases/{case_id}")
cf = data["case_file"] or {}

left, right = st.columns([3, 2])
with left:
    st.subheader("Why it's here")
    for r in cf.get("escalation_reasons", []) or [data["case"]["escalation_reason"]]:
        st.warning(r)
    if cf.get("manipulation_flagged"):
        st.error("Manipulation attempt detected in the customer note. The AI never saw the raw note.")
    st.subheader("Case summary")
    st.write(cf.get("summary", "—"))
    st.subheader("Policy facts per line")
    st.dataframe([{k: ln.get(k) for k in ("return_line_id", "category", "reason_code", "condition", "sku_matches",
                                          "days_since_delivery", "window_days", "final_sale", "max_refundable",
                                          "objective_deny_code")}
                  for ln in (cf.get("policy") or {}).get("lines", [])], use_container_width=True)
with right:
    risk = cf.get("risk") or {}
    st.metric("Risk score", risk.get("score") if risk.get("score") is not None else "unavailable")
    st.caption("; ".join(risk.get("reasons", [])))
    st.metric("Confidence", cf.get("confidence") if cf.get("confidence") is not None else "—")
    st.subheader("Proposal")
    proposal = cf.get("proposal")
    st.json(proposal or {"note": "no AI proposal; use Edit to write one"})

st.subheader("Similar past cases")
st.caption("For reference only. Resolved cases with the same claim reason, from other customers, matched on the "
           "claim and evidence facts. The AI never sees these and they do not change the proposal.")
try:
    sim = api("GET", f"/review/cases/{case_id}/similar")
except httpx.HTTPError as exc:
    sim = {"status": "unavailable", "reason": str(exc), "cases": []}
if sim["status"] != "ok":
    st.info(f"Not available: {sim.get('reason', sim['status'])}.")
elif not sim["cases"]:
    st.info("No close precedents yet.")
else:
    st.dataframe([{"case": p["case_id"], "similarity": p["similarity"], "outcome": p["resolution"],
                   "refund": p["refund_amount"], "decided by": p["decided_by"],
                   "denial code": p["denial_reason_code"] or "", "resolved": str(p["resolved_at"])[:10]}
                  for p in sim["cases"]], width="stretch", hide_index=True)
    for p in sim["cases"]:
        with st.expander(f"{p['case_id']}: {p['resolution']} (${p['refund_amount']:.2f}, {p['decided_by']})"):
            st.text(p["facts"])
            if p["rationale"]:
                st.caption(f"Rationale: {p['rationale']}")

st.subheader("Decide")
note = st.text_area("Note (shown in the audit log)")
c1, c2, c3 = st.columns(3)
if c1.button("Approve proposal", disabled=not proposal, type="primary"):
    api("POST", f"/review/cases/{case_id}/action", json={"reviewer_id": reviewer, "action": "approve", "note": note})
    st.success("Approved. Execution is queued.")
if c3.button("Reject claim"):
    api("POST", f"/review/cases/{case_id}/action", json={"reviewer_id": reviewer, "action": "reject", "note": note})
    st.success("Rejected. The customer will be notified.")
with st.expander("Edit decision (re-validated against policy before anything executes)"):
    edited = st.text_area("Decision JSON", value=json.dumps(proposal or {"lines": [], "overall_rationale": "",
                                                                         "self_rating": 1.0}, indent=2), height=300)
    if st.button("Submit edit"):
        try:
            api("POST", f"/review/cases/{case_id}/action",
                json={"reviewer_id": reviewer, "action": "edit", "edited_decision": json.loads(edited), "note": note})
            st.success("Submitted. If it breaks a rule, the case returns here with the errors.")
        except (json.JSONDecodeError, httpx.HTTPStatusError) as exc:
            st.error(f"Not submitted: {exc}")

with st.expander("Evidence and audit trail"):
    st.json({"evidence": data["evidence"], "audit": data["audit"]})
