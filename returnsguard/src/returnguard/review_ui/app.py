"""Reviewer UI (Streamlit). Queue sorted by SLA, case file, approve / edit / reject, ops panel.

    streamlit run src/returnguard/review_ui/app.py
"""

from __future__ import annotations

import html
import json
import os
import re
from datetime import UTC, datetime

import httpx
import streamlit as st

API = os.getenv("API_BASE_URL", "http://localhost:8000")
REVIEWER_KEY = os.getenv("REVIEWER_API_KEY", "dev-reviewer-key")
OPS_KEY = os.getenv("OPS_API_KEY", "dev-ops-key")
CONFIDENCE_THRESHOLD = 0.75

st.set_page_config(page_title="ReturnGuard review", page_icon="📦", layout="wide")

st.markdown("""
<style>
.block-container{padding-top:2rem;max-width:1280px}
h1,h2,h3{letter-spacing:-.01em}
.rg-card{background:#fff;border:1px solid #d6e3dd;border-radius:14px;padding:18px 20px;margin-bottom:14px}
.rg-head{display:flex;flex-wrap:wrap;gap:12px 28px;align-items:baseline}
.rg-id{font-size:30px;font-weight:800;color:#1d2b3a}
.rg-sub{color:#5a6878;font-size:15px}
.rg-badge{display:inline-block;padding:3px 10px;border-radius:999px;font-size:13px;font-weight:700;margin-right:6px}
.t1{background:#dff3ea;color:#16603f}.t2{background:#fdf0cf;color:#7a5600}.t3{background:#fbe0d9;color:#8a2a17}
.ok{background:#dff3ea;color:#16603f}.warn{background:#fdf0cf;color:#7a5600}.bad{background:#fbe0d9;color:#8a2a17}
.neutral{background:#e8edf3;color:#3b4a5c}
.rg-why{background:#fff8e6;border:1px solid #f1d78a;border-radius:14px;padding:14px 18px;margin-bottom:14px}
.rg-why b{color:#6b4b00}
.rg-why ul{margin:6px 0 0 0;padding-left:20px}
.rg-why li{margin:3px 0}
.rg-raw{color:#7a6a3a;font-size:13px;margin-top:6px}
.rg-line{border-left:5px solid #ccc;padding:12px 16px;border-radius:10px;background:#fafcfb;margin-bottom:10px;border:1px solid #e1ebe6}
.rg-line.full_refund{border-left:5px solid #2e9d6a}.rg-line.partial_refund{border-left:5px solid #d9a400}
.rg-line.deny{border-left:5px solid #d9452c}
.rg-amt{font-size:22px;font-weight:800;float:right}
.rg-small{color:#5a6878;font-size:14px}
.rg-meter{height:10px;background:#e3ebe7;border-radius:6px;overflow:hidden;margin:4px 0 2px}
.rg-meter i{display:block;height:100%;border-radius:6px}
.rg-row{display:grid;grid-template-columns:7.5em 1fr 3em;gap:10px;align-items:center;font-size:14px;margin:6px 0}
.rg-check{display:grid;grid-template-columns:1.4em 1fr;gap:4px 6px;font-size:14px;margin:4px 0}
.rg-tl{border-left:2px solid #cfdcd6;margin-left:6px;padding-left:14px}
.rg-tl div{margin:0 0 10px;position:relative;font-size:14px}
.rg-tl div:before{content:"";position:absolute;left:-20px;top:6px;width:10px;height:10px;border-radius:50%;background:#1f6f78}
</style>
""", unsafe_allow_html=True)

e = html.escape


def api(method: str, path: str, key: str = REVIEWER_KEY, timeout: float = 10, **kw):
    r = httpx.request(method, f"{API}{path}", headers={"X-API-Key": key}, timeout=timeout, **kw)
    r.raise_for_status()
    return r.json()


def money(v) -> str:
    return f"${float(v or 0):,.2f}"


def due_text(sla_due: str | None) -> tuple[str, str]:
    """('due in 5h 20m', css class) from the SLA timestamp."""
    if not sla_due:
        return "no SLA", "neutral"
    mins = int((datetime.fromisoformat(str(sla_due)) - datetime.now(UTC)).total_seconds() // 60)
    if mins < 0:
        return f"overdue by {-mins // 60}h {-mins % 60}m", "bad"
    return f"due in {mins // 60}h {mins % 60}m", "bad" if mins < 240 else "warn" if mins < 720 else "ok"


REASONS = [  # (pattern, plain-language explanation)
    (r"confidence [\d.]+ below threshold", "The AI wasn't confident enough to act on its own (below 0.75)."),
    (r"risk [\d.]+ (>|above) 0\.7", "The fraud-risk score is above 0.7, so a person must decide."),
    (r"(amount|refund) \$[\d,.]+ (>|above) \$250", "The refund is above the $250 limit for automatic approval."),
    (r"denial not based on an objective policy fact", "The AI proposed a denial. Only a person may deny a claim on judgement."),
    (r"not-received claim against proof of delivery", "The customer says it never arrived, but the carrier shows it delivered."),
    (r"AI unavailable", "The AI service couldn't be reached, so the case came straight to you."),
    (r"exceeds cap", "The AI cost limit for this case was reached."),
    (r"edit rejected", "Your last edit broke a policy rule. See the details below."),
    (r"evidence.*(missing|stale)", "Some evidence is missing or out of date."),
]
QUIET = re.compile(r"Tier 3 case \(mandatory human\)")


def explain(reasons: list[str]) -> list[str]:
    out = []
    for r in reasons:
        for pat, text in REASONS:
            if re.search(pat, r, re.IGNORECASE):
                out.append(text)
                break
        else:
            if not QUIET.search(r):
                out.append(r)
    return list(dict.fromkeys(out))


RESOLUTION = {"full_refund": ("Full refund", "ok"), "partial_refund": ("Partial refund", "warn"),
              "deny": ("Deny", "bad")}
DISPOSITION = {"restock": "put back on sale", "refurbish": "send for refurbishment",
               "liquidate": "sell off as damaged stock", "none": "nothing to do with the item"}
PARTS = {"evidence": "How complete and fresh the evidence is",
         "validation": "How cleanly the proposal passed the rule checks",
         "consistency": "Whether a second AI pass agreed",
         "self_rating": "The AI's own confidence"}


def meter(value: float, good: bool = True) -> str:
    v = max(0.0, min(1.0, float(value)))
    color = ("#2e9d6a" if v >= .75 else "#d9a400" if v >= .5 else "#d9452c") if good else \
            ("#d9452c" if v > .7 else "#d9a400" if v > .2 else "#2e9d6a")
    return f'<div class="rg-meter"><i style="width:{v * 100:.0f}%;background:{color}"></i></div>'


MSG_STATUS = {"done": ("sent", "ok"), "pending": ("waiting for the refund to finish", "warn"),
              "in_flight": ("sending", "warn"), "failed": ("failed to send", "bad"),
              "cancelled": ("not sent", "neutral")}


def msg_source(source: str | None) -> str:
    return "drafted by AI, checked against the decision" if source == "ai" else "standard template"


def show_message(msg: dict) -> None:
    """Status and source badges, then the subject and body exactly as sent."""
    sent = MSG_STATUS.get(msg.get("status"), (msg.get("status") or "unknown", "neutral"))
    st.markdown(f"<span class='rg-badge {sent[1]}'>{e(sent[0])}</span>"
                f"<span class='rg-badge neutral'>{e(msg_source(msg.get('source')))}</span>", unsafe_allow_html=True)
    with st.container(border=True):
        st.markdown(f"**{e(msg.get('subject') or '')}**")
        st.text(msg.get("body") or "")


# ------------------------------------------------------------------ sidebar
with st.sidebar:
    st.markdown("## 📦 ReturnGuard")
    st.caption("Return claims the AI couldn't settle alone come here for a person to decide.")
    reviewer = st.text_input("Your reviewer ID", value=st.session_state.get("reviewer", "reviewer-1"))
    st.session_state["reviewer"] = reviewer
    page = st.radio("Page", ["Review queue", "Accepted claims", "Customer messages", "Operations"], label_visibility="collapsed")
    with st.expander("How tiers work"):
        st.markdown("- **Tier 1**: up to $75 and risk ≤ 0.2. Settled automatically.\n"
                    "- **Tier 2**: up to $250 and risk ≤ 0.7. Automatic only if the AI is at least 75% confident.\n"
                    "- **Tier 3**: anything larger or riskier. Always a person.\n\n"
                    "The AI never denies a claim on suspicion: those always come to you.")

flash = st.session_state.pop("flash", None)
if flash:
    st.success(flash)

# ------------------------------------------------------------------ operations
if page == "Operations":
    st.title("Operations")
    ks = api("GET", "/admin/kill-switch", OPS_KEY)["on"]
    with st.container(border=True):
        a, b = st.columns([3, 1])
        a.markdown(f"### Kill switch: {'🔴 ON' if ks else '🟢 off'}")
        a.caption("When on, the AI stops acting on its own and every case goes to a person. "
                  "Use it if the AI misbehaves or a policy changes.")
        if b.button("Turn off" if ks else "Turn ON", type="secondary" if ks else "primary", width="stretch"):
            api("POST", "/admin/kill-switch", OPS_KEY, json={"on": not ks, "actor": reviewer})
            st.session_state["flash"] = f"Kill switch turned {'off' if ks else 'on'}."
            st.rerun()
    m = api("GET", "/metrics/summary", OPS_KEY)
    o = m["overall"]
    n = max(int(o["cases"] or 0), 1)
    cols = st.columns(5)
    cols[0].metric("Cases", o["cases"])
    cols[1].metric("Settled automatically", o["auto_resolved"], f"{o['auto_resolved'] / n:.0%} of cases",
                   delta_color="off")
    cols[2].metric("Waiting for review", o["awaiting_review"])
    cols[3].metric("Waiting for the item", o["parked"])
    cols[4].metric("Avg AI cost per case", f"${float(o['avg_cost_usd'] or 0):.4f}")
    if o.get("p95_auto_seconds"):
        st.caption(f"95% of automatic decisions finish within {float(o['p95_auto_seconds']):.1f} seconds. "
                   f"Decided by people so far: {o.get('human_decided', 0)}.")
    st.subheader("Fairness check: denials by customer segment")
    st.caption("Denial rates should look similar across segments. A large gap is worth investigating.")
    rows = [{"Segment": r["segment"], "Decisions": r["decisions"], "Denials": r["denials"],
             "Denial rate": (r["denials"] / r["decisions"]) if r["decisions"] else 0.0}
            for r in m["denials_by_segment"]]
    st.dataframe(rows, hide_index=True, width="stretch",
                 column_config={"Denial rate": st.column_config.ProgressColumn(format="percent", min_value=0,
                                                                                max_value=1)})
    st.stop()

# ------------------------------------------------------------------ accepted claims
if page == "Accepted claims":
    st.title("Accepted claims")
    st.caption("Claims that were found valid and granted a full or partial refund, newest first. "
               "Read-only: nothing here needs a decision.")
    rows = api("GET", "/review/accepted")
    if not rows:
        st.info("No accepted claims yet. They appear here once a refund is decided.")
        st.stop()

    def who(d: str) -> str:
        return "AI" if d.startswith("system:") else "Person (" + d.split(":", 1)[-1] + ")"

    f1, f2, f3 = st.columns([2, 2, 3])
    outcomes = f1.multiselect("Outcome", ["full_refund", "partial_refund"], default=["full_refund", "partial_refund"],
                              format_func=lambda r: RESOLUTION[r][0])
    deciders = f2.multiselect("Decided by", ["AI", "Person"], default=["AI", "Person"])
    search = f3.text_input("Search", placeholder="Case, order or customer ID").strip().upper()
    shown = [r for r in rows if r["resolution"] in outcomes
             and who(r["decided_by"]).split(" ")[0] in deciders
             and (not search or search in f"{r['case_id']} {r['order_id']} {r['customer_id']}".upper())]

    if not shown:
        st.info("No accepted claims match these filters.")
        st.stop()
    total_refund = sum(float(r["refund_amount"]) for r in shown)
    ai_share = sum(r["decided_by"].startswith("system:") for r in shown) / max(len(shown), 1)
    m = st.columns(4)
    m[0].metric("Accepted claims", len(shown))
    m[1].metric("Total refunded", money(total_refund))
    m[2].metric("Average refund", money(total_refund / max(len(shown), 1)))
    m[3].metric("Decided by the AI", f"{ai_share:.0%}")

    table = [{"Case": r["case_id"], "Outcome": RESOLUTION.get(r["resolution"], (r["resolution"],))[0],
              "Refund": float(r["refund_amount"]), "Claim reason": (r["claim_reason"] or "").replace("_", " "),
              "Tier": r["tier"], "Decided by": who(r["decided_by"]),
              "Status": "refunded" if r["status"] == "resolved" else "refund in progress",
              "Decided": str(r["decided_at"])[:16].replace("T", " "), "Order": r["order_id"],
              "Customer": r["customer_id"]} for r in shown]
    pick = st.dataframe(table, hide_index=True, width="stretch", on_select="rerun", selection_mode="single-row",
                        column_config={"Refund": st.column_config.NumberColumn(format="$%.2f")})
    sel = pick.selection.rows if pick and pick.selection else []
    if not sel:
        st.caption("Select a row to see how each item was handled and why.")
        st.stop()
    r = shown[sel[0]]
    st.subheader(f"{r['case_id']} · {money(r['refund_amount'])} · decided by {who(r['decided_by'])}")
    for ln in r["lines"] or []:
        label, _cls = RESOLUTION.get(ln["resolution"], (ln["resolution"], "neutral"))
        st.markdown(f"""<div class="rg-line {e(ln['resolution'])}">
<span class="rg-amt">{money(ln.get('refund_amount'))}</span>
<span class="rg-badge {_cls}">{e(label)}</span> <b>{e(ln['return_line_id'])}</b><br>
<span class="rg-small">Item: {e(DISPOSITION.get(ln.get('disposition') or 'none', ln.get('disposition') or ''))}</span>
<div style="margin-top:6px">{e(ln.get('rationale') or '')}</div></div>""", unsafe_allow_html=True)
    if r.get("rationale"):
        st.caption("Overall: " + r["rationale"])
    msg = r.get("customer_message")
    st.markdown("#### Message to the customer")
    if not msg:
        st.caption("No message was queued for this decision (decided before customer messages were added).")
    else:
        show_message(msg)
    st.stop()

# ------------------------------------------------------------------ customer messages
if page == "Customer messages":
    st.title("Customer messages")
    st.caption("Every outcome message sent to a customer, for refunds and denials alike, newest first. "
               "Each one was checked against the decision before it was queued, so it can't promise more "
               "than was decided. Read-only.")
    rows = api("GET", "/review/messages")
    if not rows:
        st.info("No customer messages yet. One is queued with every decision.")
        st.stop()

    OUTCOMES = {"refunded": ("full_refund", "partial_refund"), "denied": ("deny",)}
    f1, f2, f3, f4 = st.columns([2, 2, 2, 3])
    kinds = f1.multiselect("Outcome", ["refunded", "denied"], default=["refunded", "denied"],
                           format_func=str.capitalize)
    statuses = f2.multiselect("Status", list(MSG_STATUS), default=list(MSG_STATUS),
                              format_func=lambda s: MSG_STATUS[s][0])
    sources = f3.multiselect("Written by", ["ai", "template"], default=["ai", "template"],
                             format_func=lambda s: "AI (checked)" if s == "ai" else "Template")
    search = f4.text_input("Search", placeholder="Case, order, customer or text", key="msg_search").strip().upper()
    allowed = {res for k in kinds for res in OUTCOMES[k]}
    shown = [r for r in rows if r["resolution"] in allowed and r["status"] in statuses
             and (r["source"] if r["source"] == "ai" else "template") in sources
             and (not search or search in " ".join(str(r.get(k) or "") for k in
                                                     ("case_id", "order_id", "customer_id", "subject", "body")).upper())]
    if not shown:
        st.info("No messages match these filters.")
        st.stop()

    n = len(shown)
    m = st.columns(4)
    m[0].metric("Messages", n)
    m[1].metric("Sent", sum(r["status"] == "done" for r in shown))
    m[2].metric("Drafted by the AI", f"{sum(r['source'] == 'ai' for r in shown) / n:.0%}")
    m[3].metric("Failed to send", sum(r["status"] == "failed" for r in shown))

    table = [{"Case": r["case_id"], "Outcome": RESOLUTION.get(r["resolution"], (r["resolution"],))[0],
              "Amount": float(r["refund_amount"] or 0), "Subject": r["subject"] or "",
              "Status": MSG_STATUS.get(r["status"], (r["status"],))[0],
              "Written by": "AI (checked)" if r["source"] == "ai" else "Template",
              "Queued": str(r["queued_at"])[:16].replace("T", " "), "Customer": r["customer_id"]} for r in shown]
    pick = st.dataframe(table, hide_index=True, width="stretch", on_select="rerun", selection_mode="single-row",
                        key="msg_table", column_config={"Amount": st.column_config.NumberColumn(format="$%.2f")})
    sel = pick.selection.rows if pick and pick.selection else []
    if not sel:
        st.caption("Select a row to read the full message.")
        st.stop()
    r = shown[sel[0]]
    st.subheader(f"{r['case_id']} · {RESOLUTION.get(r['resolution'], (r['resolution'],))[0]} · "
                 f"{money(r['refund_amount'])}")
    st.caption(f"Order {r['order_id']} · customer {r['customer_id']} · queued "
               f"{str(r['queued_at'])[:16].replace('T', ' ')}"
               + (f" · sent {str(r['sent_at'])[:16].replace('T', ' ')}" if r.get("sent_at") else ""))
    show_message(r)
    if r["status"] == "failed" and r.get("last_error"):
        st.error(f"Sending failed after {r['attempts']} attempt(s): {r['last_error']}")
    st.stop()

# ------------------------------------------------------------------ review queue
queue = api("GET", "/review/queue")
st.title("Review queue")
if not queue:
    st.info("🎉 Nothing waiting for review.")
    st.stop()
first_due, _ = due_text(queue[0].get("sla_due"))
st.caption(f"{len(queue)} case{'s' if len(queue) != 1 else ''} need a decision · oldest is {first_due} "
           f"· reviews are due within 24 hours")

labels = {}
for q in queue:
    d, _cls = due_text(q.get("sla_due"))
    labels[q["case_id"]] = f"{q['case_id']}   ·   Tier {q['tier'] or '–'}   ·   {d}"
case_id = st.selectbox("Choose a case (most urgent first)", [q["case_id"] for q in queue],
                       format_func=lambda i: labels[i])
data = api("GET", f"/review/cases/{case_id}")
case, cf = data["case"], data["case_file"] or {}
proposal = cf.get("proposal")
policy = cf.get("policy") or {}
pol_lines = {ln["return_line_id"]: ln for ln in policy.get("lines", [])}
qrow = next(q for q in queue if q["case_id"] == case_id)
due, due_cls = due_text(qrow.get("sla_due"))
tier = case.get("tier") or cf.get("tier")
total = sum(float(ln.get("refund_amount") or 0) for ln in (proposal or {}).get("lines", []))

st.markdown(f"""<div class="rg-card"><div class="rg-head">
<span class="rg-id">{e(case_id)}</span>
<span><span class="rg-badge t{tier or 3}">Tier {e(str(tier or '–'))}</span><span class="rg-badge {due_cls}">{e(due)}</span>
{'<span class="rg-badge bad">⚠ manipulation attempt</span>' if cf.get('manipulation_flagged') else ''}</span>
<span class="rg-sub">Order {e(case['order_id'])}</span>
<span class="rg-sub">AI proposes <b>{money(total) if proposal else 'nothing'}</b>
 of {money(policy.get('total_max_refundable'))} refundable</span>
</div></div>""", unsafe_allow_html=True)

reasons = cf.get("escalation_reasons") or [case.get("escalation_reason") or ""]
plain = explain([r for r in reasons if r])
st.markdown('<div class="rg-why"><b>Why this case needs you</b><ul>' + "".join(f"<li>{e(p)}</li>" for p in plain)
            + f'</ul><div class="rg-raw">System detail: {e("; ".join(reasons))}</div></div>', unsafe_allow_html=True)
if cf.get("manipulation_flagged"):
    st.error("The customer's note tried to give the AI instructions. It was ignored and the AI only saw a "
             "cleaned summary. Decide on the evidence as usual.")

left, right = st.columns([3, 2], gap="large")
with left:
    facts = cf.get("intake_facts") or {}
    st.subheader("What the customer says")
    st.markdown(f"> {e(facts.get('sanitized_summary') or 'No summary available.')}")
    if facts.get("requests_policy_exception"):
        st.caption("The customer is asking for an exception to the policy.")

    st.subheader("The AI's proposal")
    if not proposal:
        st.info("The AI made no proposal. Use **Edit decision** below to write one, or reject the claim.")
    else:
        for ln in proposal["lines"]:
            p = pol_lines.get(ln["return_line_id"], {})
            label, cls = RESOLUTION.get(ln["resolution"], (ln["resolution"], "neutral"))
            st.markdown(f"""<div class="rg-line {e(ln['resolution'])}">
<span class="rg-amt">{money(ln.get('refund_amount'))}</span>
<span class="rg-badge {cls}">{e(label)}</span> <b>{e(p.get('sku', ''))}</b>
<span class="rg-small">· {e(p.get('category', ''))} · {e(ln['return_line_id'])}</span><br>
<span class="rg-small">Item: {e(DISPOSITION.get(ln.get('disposition') or 'none', ln.get('disposition') or ''))}
 · up to {money(p.get('max_refundable'))} refundable</span>
<div style="margin-top:6px">{e(ln.get('rationale') or '')}</div></div>""", unsafe_allow_html=True)
        if proposal.get("overall_rationale"):
            st.caption("Overall: " + proposal["overall_rationale"])

    st.subheader("AI case summary")
    st.write(cf.get("summary") or "—")

    st.subheader("Ask the AI about this case")
    st.caption("For example: \"Why 50% and not 70%?\" or \"What does the inspection say about the box?\" "
               "The AI only explains, using the same masked case file. It can't change anything; you decide.")
    for qa in [a["detail"] for a in data["audit"] if a["event"] == "reviewer_question"]:
        with st.chat_message("user"):
            st.markdown(f"**{e(qa.get('reviewer', ''))}:** {e(qa.get('question', ''))}")
        with st.chat_message("assistant"):
            st.markdown(e(qa.get("answer", "")))
            if qa.get("facts_used"):
                st.caption("Based on: " + ", ".join(qa["facts_used"]))
    with st.form(f"ask-{case_id}", clear_on_submit=True):
        question = st.text_input("Your question", max_chars=500, placeholder="Why this amount?")
        if st.form_submit_button("Ask") and question.strip():
            try:
                with st.spinner("Asking the AI..."):
                    api("POST", f"/review/cases/{case_id}/ask",
                        json={"reviewer_id": reviewer, "question": question.strip()}, timeout=60)
                st.rerun()
            except httpx.HTTPStatusError as exc:
                st.error(exc.response.json().get("detail", str(exc)))
            except httpx.HTTPError as exc:
                st.error(f"Couldn't reach the AI: {exc}")

with right:
    conf = cf.get("confidence")
    with st.container(border=True):
        st.markdown("**AI confidence**")
        if conf is None:
            st.caption("Not scored.")
        else:
            verdict = "enough to act alone" if conf >= CONFIDENCE_THRESHOLD else "below the 0.75 bar"
            st.markdown(f"<span style='font-size:28px;font-weight:800'>{conf:.2f}</span> "
                        f"<span class='rg-small'>{verdict}</span>{meter(conf)}", unsafe_allow_html=True)
            parts = cf.get("confidence_parts") or {}
            st.markdown("".join(f"<div class='rg-row' title='{e(PARTS.get(k, k))}'><span>{e(k.replace('_', ' '))}"
                                f"</span>{meter(v)}<span>{float(v):.2f}</span></div>" for k, v in parts.items()),
                        unsafe_allow_html=True)
            st.caption("Hover a row for what it measures. The lowest part usually explains a low score.")
    risk = cf.get("risk") or {}
    with st.container(border=True):
        st.markdown("**Fraud-risk score**")
        if risk.get("score") is None:
            st.caption("Unavailable.")
        else:
            rs = float(risk["score"])
            st.markdown(f"<span style='font-size:28px;font-weight:800'>{rs:.2f}</span> "
                        f"<span class='rg-small'>{'high' if rs > .7 else 'medium' if rs > .2 else 'low'}"
                        f" (limit 0.7)</span>{meter(rs, good=False)}", unsafe_allow_html=True)
            st.caption("; ".join(risk.get("reasons", [])) or "No reasons given.")
    with st.container(border=True):
        st.markdown("**Policy checks**")
        for rid, p in pol_lines.items():
            def chk(ok, text):
                return f"<div class='rg-check'><span>{'✅' if ok else '❌'}</span><span>{e(text)}</span></div>"
            cond = p.get("condition") or "not recorded"
            st.markdown(f"<div class='rg-small' style='margin-top:6px'><b>{e(rid)}</b> · {e(p.get('reason_code') or 'no reason given')}</div>"
                        + chk(p.get("within_window"), f"Day {p.get('days_since_delivery')} of a "
                                                      f"{p.get('window_days')}-day return window")
                        + chk(p.get("sku_matches"), f"Returned item matches the order (scanned {p.get('scanned_sku')})")
                        + chk(cond in ("new", "like_new"), f"Condition: {cond}")
                        + chk(not p.get("final_sale"), "Final sale" if p.get("final_sale") else "Not final sale")
                        + (chk(False, f"Objective denial reason: {p['objective_deny_code']}")
                           if p.get("objective_deny_code") else ""), unsafe_allow_html=True)
        if policy.get("ambiguity_reasons"):
            st.caption("Why the rules alone can't settle it: " + "; ".join(policy["ambiguity_reasons"]))

# ------------------------------------------------------------------ decide
st.divider()
st.subheader("Your decision")
note = st.text_area("Note for the audit log", placeholder="Why you decided this way (kept in the audit trail)")
c1, c2, c3 = st.columns(3)
with c1:
    if st.button("✅ Approve the AI's proposal", disabled=not proposal, type="primary", width="stretch"):
        api("POST", f"/review/cases/{case_id}/action", json={"reviewer_id": reviewer, "action": "approve", "note": note})
        st.session_state["flash"] = f"{case_id} approved. The refund and item handling are queued."
        st.rerun()
    st.caption(f"Pays {money(total)} and handles the items as proposed." if proposal else "No proposal to approve.")
with c2:
    st.button("✏️ Edit below", disabled=True, width="stretch", help="Open 'Edit the decision' below.")
    st.caption("Change amounts or outcomes. Edits are checked against policy.")
with c3:
    if st.button("⛔ Reject the claim", width="stretch"):
        api("POST", f"/review/cases/{case_id}/action", json={"reviewer_id": reviewer, "action": "reject", "note": note})
        st.session_state["flash"] = f"{case_id} rejected. The customer will be notified."
        st.rerun()
    st.caption("Denies every line with no refund.")

with st.expander("✏️ Edit the decision (re-checked against policy before anything runs)"):
    st.caption("Each line needs resolution (full_refund, partial_refund or deny), refund_amount, disposition "
               "(restock, refurbish, liquidate or none) and a rationale. Refunds can't exceed what's refundable.")
    edited = st.text_area("Decision JSON", value=json.dumps(proposal or {"lines": [], "overall_rationale": "",
                                                                         "self_rating": 1.0}, indent=2), height=300)
    if st.button("Submit edit"):
        try:
            api("POST", f"/review/cases/{case_id}/action",
                json={"reviewer_id": reviewer, "action": "edit", "edited_decision": json.loads(edited), "note": note})
            st.session_state["flash"] = f"Edit for {case_id} submitted. If it breaks a rule, the case comes back with the errors."
            st.rerun()
        except (json.JSONDecodeError, httpx.HTTPStatusError) as exc:
            st.error(f"Not submitted: {exc}")

# ------------------------------------------------------------------ reference
st.divider()
st.subheader("Similar past cases")
st.caption("For reference only: resolved cases with the same claim reason, from other customers. "
           "The AI never sees these and they don't change the proposal.")
try:
    sim = api("GET", f"/review/cases/{case_id}/similar")
except httpx.HTTPError as exc:
    sim = {"status": "unavailable", "reason": str(exc), "cases": []}
if sim["status"] != "ok":
    st.info(f"Not available: {sim.get('reason', sim['status'])}.")
elif not sim["cases"]:
    st.info("No close precedents yet. They build up as cases are resolved.")
else:
    st.dataframe([{"Case": p["case_id"], "Similarity": float(p["similarity"]), "Outcome": p["resolution"],
                   "Refund": float(p["refund_amount"]), "Decided by": p["decided_by"],
                   "Denial code": p["denial_reason_code"] or "", "Resolved": str(p["resolved_at"])[:10]}
                  for p in sim["cases"]], hide_index=True, width="stretch",
                 column_config={"Similarity": st.column_config.ProgressColumn(format="%.2f", min_value=0, max_value=1),
                                "Refund": st.column_config.NumberColumn(format="$%.2f")})
    for p in sim["cases"]:
        with st.expander(f"{p['case_id']}: {p['resolution']} ({money(p['refund_amount'])}, {p['decided_by']})"):
            st.text(p["facts"])
            if p["rationale"]:
                st.caption(f"Rationale: {p['rationale']}")

tl, ev = st.columns(2, gap="large")
with tl, st.expander("🕒 What happened so far"):
    st.markdown('<div class="rg-tl">' + "".join(
        f"<div><b>{e(a['event'].replace('_', ' '))}</b> <span class='rg-small'>{e(str(a['at'])[11:19])}</span>"
        f"<br><span class='rg-small'>{e(json.dumps(a.get('detail') or {})[:160])}</span></div>"
        for a in data["audit"]) + "</div>", unsafe_allow_html=True)
with ev, st.expander("🗂 Raw evidence"):
    for item in data["evidence"]:
        flags = (" · stale" if item.get("stale") else "") + (" · missing" if item.get("missing") else "")
        st.markdown(f"**{item['source']}**{flags}")
        st.json(item.get("payload") or {}, expanded=False)
