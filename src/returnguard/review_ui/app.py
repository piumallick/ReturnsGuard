"""Reviewer UI (Streamlit). Queue sorted by SLA, case file, approve / change / reject, ops panel.

    streamlit run src/returnguard/review_ui/app.py

The review page is laid out around the decision: why the case is here and what the AI suggests on the
left, the decision panel on the right, and the supporting detail (checks, Q&A, precedents, history) in tabs.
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
.block-container{padding-top:4.2rem;max-width:1400px}
h1,h2,h3{letter-spacing:-.01em}
.rg-card{background:#fff;border:1px solid #d6e3dd;border-radius:14px;padding:16px 20px;margin-bottom:14px}
.rg-head{display:flex;flex-wrap:wrap;gap:10px 22px;align-items:center}
.rg-id{font-size:30px;font-weight:900;color:#0b3d91}
.rg-sub{color:#5a6878;font-size:15px}
.rg-badge{display:inline-block;padding:3px 10px;border-radius:999px;font-size:13px;font-weight:700;margin-right:6px}
.t1{background:#dff3ea;color:#16603f}.t2{background:#fdf0cf;color:#7a5600}.t3{background:#fbe0d9;color:#8a2a17}
.ok{background:#dff3ea;color:#16603f}.warn{background:#fdf0cf;color:#7a5600}.bad{background:#fbe0d9;color:#8a2a17}
.neutral{background:#e8edf3;color:#3b4a5c}
.rg-why{background:#fff8e6;border:1px solid #f1d78a;border-radius:14px;padding:14px 18px;margin-bottom:14px}
.rg-why b{color:#6b4b00}
.rg-why ul{margin:6px 0 0 0;padding-left:20px}
.rg-why li{margin:3px 0}
.rg-why details{color:#7a6a3a;font-size:13px;margin-top:6px}
.rg-why summary{cursor:pointer}
.rg-say{border-left:4px solid #b9cbc3;padding:4px 0 4px 14px;color:#3b4a5c;margin:0 0 16px}
.rg-label{font-size:13px;font-weight:700;text-transform:uppercase;letter-spacing:.04em;color:#5a6878;margin:4px 0 6px}
.rg-total{font-size:20px;font-weight:800;color:#1d2b3a;margin-bottom:8px}
.rg-line{border-left:5px solid #ccc;padding:12px 16px;border-radius:10px;background:#fafcfb;margin-bottom:10px;border:1px solid #e1ebe6}
.rg-line.full_refund{border-left:5px solid #2e9d6a}.rg-line.partial_refund{border-left:5px solid #d9a400}
.rg-line.deny{border-left:5px solid #d9452c}
.rg-amt{font-size:22px;font-weight:800;float:right}
.rg-small{color:#5a6878;font-size:14px}
.rg-meter{height:10px;background:#e3ebe7;border-radius:6px;overflow:hidden;margin:4px 0 2px}
.rg-meter i{display:block;height:100%;border-radius:6px}
.rg-row{display:grid;grid-template-columns:10.5em 1fr 3em;gap:10px;align-items:center;font-size:14px;margin:6px 0}
.rg-check{display:grid;grid-template-columns:1.6em 1fr;gap:4px 6px;font-size:14px;margin:4px 0}
.rg-glance{display:grid;grid-template-columns:1fr auto;gap:6px 10px;font-size:14px;margin:2px 0}
.rg-glance b{text-align:right}
.rg-tl{border-left:2px solid #cfdcd6;margin-left:6px;padding-left:14px}
.rg-tl div{margin:0 0 10px;position:relative;font-size:14px}
.rg-tl div:before{content:"";position:absolute;left:-20px;top:6px;width:10px;height:10px;border-radius:50%;background:#1f6f78}
/* ---- bright, bold brand ---- */
.rg-brand{display:flex;align-items:center;gap:10px;margin:2px 0 4px}
.rg-brand .logo{width:42px;height:42px;border-radius:12px;background:linear-gradient(135deg,#00e0b8,#2f80ff);
  display:flex;align-items:center;justify-content:center;font-size:24px;box-shadow:0 4px 14px rgba(0,224,184,.45)}
.rg-brand .word{font-size:27px;font-weight:900;letter-spacing:-.03em;color:#fff;line-height:1}
.rg-brand .word b{background:linear-gradient(90deg,#3dffd2,#6aa7ff);-webkit-background-clip:text;
  -webkit-text-fill-color:transparent;font-weight:900}
.rg-tag{color:#9fc4dd;font-size:12.5px;margin:0 0 8px}
.rg-topbar{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:8px 16px;
  background:linear-gradient(90deg,#0b3d91 0%,#0a7ea4 55%,#00c9a7 100%);color:#fff;border-radius:18px;
  padding:14px 22px;margin:0 0 16px;box-shadow:0 8px 24px rgba(11,61,145,.22)}
.rg-topbar .name{font-size:24px;font-weight:900;letter-spacing:-.03em}
.rg-topbar .crumb{font-size:14px;opacity:.95}
.rg-topbar .crumb b{font-weight:800}
.rg-jump{display:flex;flex-wrap:wrap;gap:8px;margin:0 0 14px}
.rg-jump a{background:#e8f6f3;color:#0a5f73 !important;text-decoration:none !important;font-weight:700;
  font-size:13.5px;padding:6px 14px;border-radius:999px;border:1px solid #c9e8e1}
.rg-jump a:hover{background:#00c9a7;color:#fff !important}
.rg-navhint{color:#9fc4dd;font-size:12px;margin-top:-4px}
/* ---- modern look ---- */
html,body,[class*="css"]{font-family:Inter,-apple-system,"Segoe UI",Roboto,Helvetica,Arial,sans-serif}
[data-testid="stSidebar"]{background:linear-gradient(180deg,#0b2a6f 0%,#0a5c8a 55%,#08877f 100%);border-right:0}
[data-testid="stSidebar"] *{color:#dbe6ee}
[data-testid="stSidebar"] .stRadio label{padding:9px 12px;border-radius:12px;font-weight:600;width:100%}
[data-testid="stSidebar"] .stRadio label:hover{background:rgba(255,255,255,.16)}
[data-testid="stSidebar"] .stRadio label:has(input:checked){background:rgba(255,255,255,.95)}
[data-testid="stSidebar"] .stRadio label:has(input:checked) *{color:#0b2a6f !important;font-weight:800}
[data-testid="stSidebar"] .stRadio [data-baseweb="radio"]>div:first-child{display:none}
[data-testid="stSidebar"] hr{border-color:rgba(255,255,255,.25)}
[data-testid="stSidebar"] input{color:#1d2b3a}
h1{font-weight:800;letter-spacing:-.02em}
.rg-card,.rg-line,.rg-why{box-shadow:0 1px 2px rgba(16,40,60,.05),0 4px 14px rgba(16,40,60,.05)}
.rg-card{border-color:#e3ece8}
button[kind="primary"]{border-radius:12px;font-weight:700}
button[kind="secondary"]{border-radius:12px}
[data-baseweb="tab-list"]{gap:6px}
[data-baseweb="tab"]{border-radius:10px 10px 0 0;padding:8px 14px}
.rg-hero{background:linear-gradient(135deg,#12506b 0%,#1f6f78 55%,#2e9d8a 100%);color:#fff;border-radius:20px;
  padding:26px 30px;margin:0 0 18px;box-shadow:0 8px 28px rgba(18,80,107,.25)}
.rg-hero h2{margin:0 0 6px;color:#fff;font-size:28px;letter-spacing:-.02em}
.rg-hero p{margin:0;color:#d9f0ee;font-size:15px;max-width:60em}
.rg-flow{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin-top:16px;font-size:13px}
.rg-flow span{background:rgba(255,255,255,.16);border-radius:999px;padding:4px 12px}
.rg-flow i{font-style:normal;opacity:.7}
.rg-rag{display:inline-block;background:#e4f3f1;color:#14595f;border-radius:999px;padding:2px 10px;
  font-size:12px;font-weight:700;margin-left:6px;vertical-align:middle}
.rg-answer{background:#fff;border:1px solid #cfe5df;border-left:6px solid #2e9d6a;border-radius:16px;
  padding:18px 22px;margin:14px 0 10px;font-size:16px;line-height:1.55;box-shadow:0 4px 18px rgba(16,40,60,.07)}
.rg-answer.none{border-left-color:#d9a400;background:#fffaf0}
.rg-answer .lab{font-size:12px;font-weight:800;letter-spacing:.06em;text-transform:uppercase;color:#5a6878;margin-bottom:6px}
.rg-src{background:#f7faf9;border:1px solid #e1ebe6;border-radius:12px;padding:10px 14px;margin:6px 0}
.rg-src b{color:#12506b}
.rg-src .tag{float:right;font-size:12px;color:#5a6878}
textarea{font-size:16px !important;line-height:1.5 !important;border-radius:14px !important}
</style>
""", unsafe_allow_html=True)

e = html.escape


def api(method: str, path: str, key: str = REVIEWER_KEY, timeout: float = 10, **kw):
    r = httpx.request(method, f"{API}{path}", headers={"X-API-Key": key}, timeout=timeout, **kw)
    r.raise_for_status()
    return r.json()


def money(v) -> str:
    return f"${float(v or 0):,.2f}"


def nice(code: str | None) -> str:
    return (code or "").replace("_", " ")


def due_text(sla_due: str | None) -> tuple[str, str]:
    """('due in 5h 20m', css class) from the SLA timestamp."""
    if not sla_due:
        return "no SLA", "neutral"
    mins = int((datetime.fromisoformat(str(sla_due)) - datetime.now(UTC)).total_seconds() // 60)
    if mins < 0:
        return f"overdue by {-mins // 60}h {-mins % 60}m", "bad"
    return f"due in {mins // 60}h {mins % 60}m", "bad" if mins < 240 else "warn" if mins < 720 else "ok"


REASONS = [  # (pattern, short label for the queue, plain-language explanation)
    (r"confidence [\d.]+ below threshold", "AI not confident enough",
     "The AI wasn't confident enough to act on its own (below 0.75)."),
    (r"risk [\d.]+ (>|above) 0\.7", "High fraud risk",
     "The fraud-risk score is above 0.7, so a person must decide."),
    (r"(amount|refund) \$[\d,.]+ (>|above) \$250", "Over $250",
     "The refund is above the $250 limit for automatic approval."),
    (r"denial not based on an objective policy fact", "AI suggests a denial",
     "The AI suggests denying part of the claim. Only a person may deny a claim on judgement."),
    (r"not-received claim against proof of delivery", "Delivery dispute",
     "The customer says it never arrived, but the carrier shows it delivered."),
    (r"abuse investigation", "Possible abuse pattern",
     ("The abuse investigator found a pattern in this customer's earlier claims. Check its evidence below: "
      "it is a reason to look closely, not a reason to deny.")),
    (r"AI unavailable", "AI unavailable", "The AI service couldn't be reached, so the case came straight to you."),
    (r"exceeds cap", "AI cost cap reached", "The AI cost limit for this case was reached."),
    (r"edit rejected", "Edit broke a rule", "Your last change broke a policy rule. See the details below."),
    (r"evidence.*(missing|stale)", "Evidence missing", "Some evidence is missing or out of date."),
]
QUIET = re.compile(r"Tier 3 case \(mandatory human\)")


def explain(reasons: list[str], short: bool = False) -> list[str]:
    out = []
    for r in reasons:
        for pat, label, text in REASONS:
            if re.search(pat, r, re.IGNORECASE):
                out.append(label if short else text)
                break
        else:
            if not QUIET.search(r):
                out.append(r)
    out = list(dict.fromkeys(out))
    if not out and any(QUIET.search(r) for r in reasons):
        out = ["Tier 3: always a person"] if short else ["Tier 3 cases are always decided by a person."]
    return out


RESOLUTION = {"full_refund": ("Full refund", "ok"), "partial_refund": ("Partial refund", "warn"),
              "store_credit": ("Store credit", "warn"), "deny": ("Deny", "bad")}
EDIT_RESOLUTIONS = ["full_refund", "partial_refund", "deny"]
DISPOSITION = {"restock": "put back on sale", "refurbish": "send for refurbishment",
               "liquidate": "sell off as damaged stock", "return_to_vendor": "send back to the supplier",
               "destroy": "dispose of it", "none": "nothing to do (no item came back)"}
PARTS = {"evidence": ("Evidence complete", "How complete and fresh the evidence is"),
         "validation": ("Passed rule checks", "How cleanly the proposal passed the rule checks"),
         "consistency": ("Repeat answers agree", "Whether repeat AI passes reached the same outcome and amount"),
         "self_rating": ("AI's own rating", "The AI's own confidence (weighted low)")}
ICON = {"ok": "✅", "warn": "⚠️", "bad": "❌", "info": "ℹ️"}


def meter(value: float, good: bool = True) -> str:
    v = max(0.0, min(1.0, float(value)))
    color = ("#2e9d6a" if v >= .75 else "#d9a400" if v >= .5 else "#d9452c") if good else \
            ("#d9452c" if v > .7 else "#d9a400" if v > .2 else "#2e9d6a")
    return f'<div class="rg-meter"><i style="width:{v * 100:.0f}%;background:{color}"></i></div>'


def line_checks(p: dict) -> list[tuple[str, str]]:
    """Policy facts for one line, judged against what the customer claimed.

    A scanned item that differs from the order is good news for a wrong-item claim and bad news otherwise, and
    an item inspected as like-new undermines a damage claim. Showing raw pass/fail would mislead the reviewer.
    """
    reason, cond, scanned = p.get("reason_code") or "", p.get("condition"), p.get("scanned_sku")
    out = [("ok" if p.get("within_window") else "bad",
            f"Returned on day {p.get('days_since_delivery')} of a {p.get('window_days')}-day window"
            + ("" if p.get("within_window") else " (too late)")),
           ("bad", "Final-sale item") if p.get("final_sale") else ("ok", "Not a final-sale item")]
    if reason == "not_received":
        out.append(("info", "Nothing to inspect: the customer says it never arrived"))
    elif scanned is None:
        out.append(("info", "The returned item hasn't been scanned yet"))
    else:
        matches = p.get("sku_matches")
        if reason == "wrong_item":
            out.append(("ok", f"Scanned item ({scanned}) differs from the order, which supports the claim")
                       if not matches else
                       ("warn", f"Scanned item ({scanned}) matches the order, which doesn't support the claim"))
        else:
            out.append(("ok", "Returned item matches the order") if matches else
                       ("warn", f"Returned item ({scanned}) isn't what was ordered"))
        if cond is None:
            out.append(("info", "Condition not recorded"))
        elif reason == "damaged":
            out.append(("ok", "Inspected as damaged, which matches the claim") if cond == "damaged" else
                       ("warn", f"Inspected as {nice(cond)}, which doesn't match a damage claim"))
        elif cond in ("new", "like_new"):
            out.append(("ok", f"Inspected as {nice(cond)}"))
        else:
            out.append(("warn", f"Inspected as {nice(cond)} (may reduce the refund)"))
    if p.get("objective_deny_code"):
        out.append(("bad", f"Policy requires a denial: {nice(p['objective_deny_code'])}"))
    return out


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


def line_card(ln: dict, p: dict) -> str:
    label, cls = RESOLUTION.get(ln["resolution"], (ln["resolution"], "neutral"))
    item = f"<b>{e(p['sku'])}</b> <span class='rg-small'>· {e(p.get('category', ''))} · {e(ln['return_line_id'])}</span>" \
        if p.get("sku") else f"<b>{e(ln['return_line_id'])}</b>"
    cap = f" · up to {money(p.get('max_refundable'))} refundable" if p.get("max_refundable") is not None else ""
    deny = f" · reason: {e(nice(ln.get('denial_reason_code')))}" if ln.get("denial_reason_code") else ""
    return f"""<div class="rg-line {e(ln['resolution'])}">
<span class="rg-amt">{money(ln.get('refund_amount'))}</span>
<span class="rg-badge {cls}">{e(label)}</span> {item}<br>
<span class="rg-small">Item: {e(DISPOSITION.get(ln.get('disposition') or 'none', nice(ln.get('disposition'))))}{cap}{deny}</span>
<div style="margin-top:6px">{e(ln.get('rationale') or '')}</div></div>"""


# ------------------------------------------------------------------ sidebar
try:
    queue = api("GET", "/review/queue")
except httpx.HTTPError as exc:
    st.error(f"Can't reach the ReturnGuard API at {API}. Is it running? ({exc})")
    st.stop()

PAGES = {"review": f"🧾  Review queue ({len(queue)})", "policy": "📖  Ask the policy",
         "accepted": "✅  Accepted claims", "rejected": "🚫  Rejected claims", "messages": "✉️  Customer messages", "ops": "⚙️  Operations"}
with st.sidebar:
    st.markdown('<div class="rg-brand"><div class="logo">🛡️</div><div class="word">Return<b>Guard</b></div></div>'
                '<div class="rg-tag">Your AI returns agent. People decide what it can\'t.</div>', unsafe_allow_html=True)
    page = st.radio("Go to", list(PAGES), format_func=PAGES.get, label_visibility="collapsed", key="page")
    st.divider()
    reviewer = st.text_input("Signed in as", value=st.session_state.get("reviewer", "reviewer-1"),
                             help="Your reviewer ID. It is recorded in the audit log with every decision.")
    st.session_state["reviewer"] = reviewer
    with st.expander("Where search & RAG are used"):
        st.markdown("- **📖 Ask the policy** (its own page): RAG. Searches the policy "
                    "document, and the AI answers from what it found.\n"
                    "- **📚 Similar past cases** (case tab): vector search over resolved cases. No AI answer.\n"
                    "- Everything else (the AI's proposal, the checks, the amounts) does **not** use search. "
                    "The rules are enforced in code.")
    with st.expander("How cases are routed"):
        st.markdown("- **Tier 1**: up to $75 and risk ≤ 0.2. Settled automatically by the rules.\n"
                    "- **Tier 2**: up to $250 and risk ≤ 0.7. Automatic only if the AI is at least 75% confident.\n"
                    "- **Tier 3**: anything larger or riskier. Always a person.\n\n"
                    "The AI never denies a claim on suspicion: those always come to you.")

def topbar(*crumbs: str) -> None:
    trail = " &nbsp;›&nbsp; ".join(e(c) if i < len(crumbs) - 1 else f"<b>{e(c)}</b>" for i, c in enumerate(crumbs))
    st.markdown(f'<div class="rg-topbar"><span class="name">🛡️ ReturnGuard</span><span class="crumb">{trail}</span></div>',
                unsafe_allow_html=True)


def go(target: str, **state) -> None:
    """Button callback: switch page (and set any widget values) before the next run draws them."""
    st.session_state["page"] = target
    st.session_state.update(state)


if not (page == "review" and st.session_state.get("open_case")):     # an open case uses the compact bar below
    topbar(PAGES[page].split("  ", 1)[1].split(" (")[0])
flash = st.session_state.pop("flash", None)
if flash:
    st.success(flash)

# ------------------------------------------------------------------ policy assistant (RAG)
EXAMPLES = ["Can a final-sale item be refunded if it arrived damaged?",
            "When does a case need a human reviewer?",
            "How is a coupon split across the items in an order?",
            "What happens if the customer keeps a free gift?"]
POLICY_VERSIONS = ["active", "v4.1", "v4", "v3", "v2", "v1"]


def policy_assistant(case_id: str | None, version: str | None, scope: str = "case") -> None:
    """Ask the policy document (docs/policy.md). Retrieval-augmented: the system finds the matching sections,
    the AI answers from only those, and every answer cites them."""
    key = f"policy-{scope}-{case_id or 'any'}"
    qkey = f"{key}-q"
    shown_version = version or "the active version"
    st.markdown("""<div class="rg-hero"><h2>📖 Ask the policy <span class="rg-rag" style="background:rgba(255,255,255,.2);color:#fff">uses RAG</span></h2>
<p>Type a question in plain words. The answer comes only from the policy document, with the sections it rests on.
If the document doesn't cover it, you'll be told so rather than given a guess. Advisory only: it never decides a case.</p>
<div class="rg-flow"><span>1 · Your question</span><i>→</i><span>2 · Search policy.md (keywords + meaning)</span><i>→</i>
<span>3 · AI reads only those sections</span><i>→</i><span>4 · Answer + cited sections</span></div></div>""",
                unsafe_allow_html=True)
    st.caption(f"Answering under policy **{e(str(shown_version))}**"
               + (" (this case's version)." if case_id else "."))
    st.markdown("<div class='rg-label'>Your question</div>", unsafe_allow_html=True)
    pq = st.text_area("Your question", key=qkey, height=140, max_chars=500, label_visibility="collapsed",
                      placeholder="Type your policy question here, e.g. “Can a final-sale item be refunded "
                                  "if it arrived damaged?”")
    c1, c2 = st.columns([1, 4], vertical_alignment="center")
    ask = c1.button("Ask the policy", type="primary", key=f"{key}-go", width="stretch")
    c2.caption(f"{len(pq or '')}/500 characters")
    st.markdown("<div class='rg-small'>Try one of these:</div>", unsafe_allow_html=True)
    ex = st.columns(len(EXAMPLES))
    for col, text in zip(ex, EXAMPLES):
        col.button(text, key=f"{key}-ex-{text[:12]}", width="stretch",
                   on_click=lambda t=text: st.session_state.__setitem__(qkey, t))
    if ask and (pq or "").strip():
        body = {"reviewer_id": reviewer, "question": pq.strip()}
        if case_id:
            body["case_id"] = case_id
        elif version:
            body["policy_version"] = version
        try:
            with st.spinner("Searching the policy and writing the answer..."):
                st.session_state[key] = api("POST", "/policy/ask", timeout=60, json=body)
        except httpx.HTTPStatusError as exc:
            st.error(exc.response.json().get("detail", str(exc)))
        except httpx.HTTPError as exc:
            st.error(f"Couldn't reach the policy assistant: {exc}")
    res = st.session_state.get(key)
    if res:
        st.markdown(f"""<div class="rg-answer {'' if res['covered'] else 'none'}">
<div class="lab">{'Answer' if res['covered'] else 'Not covered by the policy'} · policy {e(res['policy_version'])}</div>
{e(res['answer'])}</div>""", unsafe_allow_html=True)
        cited = [p for p in res["passages"] if p["id"] in res["citations"]]
        st.markdown(f"<div class='rg-label'>{'Sections this answer rests on' if cited else 'Closest sections found'}"
                    f"</div>", unsafe_allow_html=True)
        for p in cited or res["passages"][:3]:
            with st.expander(f"{p['id']} · {p['title']}"):
                st.markdown(p["text"])
        st.caption(f"Searched {len(res['passages'])} sections · cost ${float(res.get('cost_usd') or 0):.5f}"
                   + (f" · model {res['model']}" if res.get("model") else ""))


if page == "policy":
    st.title("Ask the policy")
    v1, v2 = st.columns(2)
    pick_v = v1.selectbox("Policy version", POLICY_VERSIONS, help="Older cases run under older versions. "
                          "Sections added in a later version are hidden when you pick an earlier one.")
    pick_c = v2.selectbox("…or answer under a case's version (optional)", ["None"] + [q["case_id"] for q in queue], key="pol_case",
                          help="Uses the policy version that case runs on. This does not open or change the case.")
    policy_assistant(None if pick_c == "None" else pick_c, None if pick_v == "active" else pick_v, scope="page")
    st.stop()

# ------------------------------------------------------------------ operations
if page == "ops":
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
if page == "accepted":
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
              "Refund": float(r["refund_amount"]), "Claim reason": nice(r["claim_reason"]),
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
        st.markdown(line_card(ln, {}), unsafe_allow_html=True)
    if r.get("rationale"):
        st.caption("Overall: " + r["rationale"])
    msg = r.get("customer_message")
    st.markdown("#### Message to the customer")
    if not msg:
        st.caption("No message was queued for this decision (decided before customer messages were added).")
    else:
        show_message(msg)
    st.stop()

# ------------------------------------------------------------------ rejected claims
if page == "rejected":
    st.title("Rejected claims")
    st.caption("Claims where every item was denied, newest first. Read-only: nothing here needs a decision. "
               "A denial is only ever decided by a person or by a clear rule, never by suspicion.")
    rows = api("GET", "/review/rejected")
    if not rows:
        st.info("No rejected claims yet. They appear here once a claim is denied.")
        st.stop()

    def who(d: str) -> str:
        return "AI" if d.startswith("system:") else "Person (" + d.split(":", 1)[-1] + ")"

    def reasons_of(r: dict) -> list[str]:
        codes = [ln.get("denial_reason_code") for ln in r["lines"] or [] if ln.get("denial_reason_code")]
        return sorted(set(codes or ([r["denial_reason_code"]] if r.get("denial_reason_code") else [])))

    all_reasons = sorted({c for r in rows for c in reasons_of(r)})
    f1, f2, f3 = st.columns([2, 3, 3])
    deciders = f1.multiselect("Decided by", ["AI", "Person"], default=["AI", "Person"])
    picked = f2.multiselect("Denial reason", all_reasons, format_func=nice, placeholder="All reasons")
    search = f3.text_input("Search", placeholder="Case, order or customer ID").strip().upper()
    shown = [r for r in rows if who(r["decided_by"]).split(" ")[0] in deciders
             and (not picked or set(picked) & set(reasons_of(r)))
             and (not search or search in f"{r['case_id']} {r['order_id']} {r['customer_id']}".upper())]
    if not shown:
        st.info("No rejected claims match these filters.")
        st.stop()
    from collections import Counter
    top = Counter(c for r in shown for c in reasons_of(r)).most_common(1)
    m = st.columns(3)
    m[0].metric("Rejected claims", len(shown))
    m[1].metric("Decided by the AI", f"{sum(r['decided_by'].startswith('system:') for r in shown) / len(shown):.0%}")
    m[2].metric("Most common reason", nice(top[0][0]) if top else "–")

    table = [{"Case": r["case_id"], "Denial reason": ", ".join(nice(c) for c in reasons_of(r)) or "–",
              "Claim reason": nice(r["claim_reason"]), "Tier": r["tier"], "Decided by": who(r["decided_by"]),
              "Decided": str(r["decided_at"])[:16].replace("T", " "), "Order": r["order_id"],
              "Customer": r["customer_id"]} for r in shown]
    pick = st.dataframe(table, hide_index=True, width="stretch", on_select="rerun", selection_mode="single-row")
    sel = pick.selection.rows if pick and pick.selection else []
    if not sel:
        st.caption("Select a row to see how each item was handled and why.")
        st.stop()
    r = shown[sel[0]]
    st.subheader(f"{r['case_id']} · denied by {who(r['decided_by'])}")
    for ln in r["lines"] or []:
        st.markdown(line_card(ln, {}), unsafe_allow_html=True)
    if r.get("rationale"):
        st.caption("Overall: " + r["rationale"])
    msg = r.get("customer_message")
    st.markdown("#### Message to the customer")
    if not msg:
        st.caption("No message was queued for this decision.")
    else:
        show_message(msg)
    st.stop()

# ------------------------------------------------------------------ customer messages
if page == "messages":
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

# ------------------------------------------------------------------ review queue: pick a case
ids = [q["case_id"] for q in queue]
if st.session_state.get("open_case") not in ids:
    st.session_state["open_case"] = None            # decided or gone: back to the list

if st.session_state["open_case"] is None:
    # ---- the list: pick a case. Opening one replaces this list with the case, so nothing needs scrolling.
    st.title("Review queue")
    if not queue:
        st.success("🎉 Nothing waiting for review. New cases appear here when the AI can't settle them alone.")
        st.stop()
    dues = [due_text(q.get("sla_due")) for q in queue]
    overdue = sum(cls == "bad" and txt.startswith("overdue") for txt, cls in dues)
    st.caption(f"**{len(queue)}** case{'s' if len(queue) != 1 else ''} waiting for a decision"
               + (f" · **{overdue} overdue**" if overdue else "")
               + " · most urgent first · reviews are due within 24 hours. **Click a row to open the case.**")
    qtable = [{"Due": d[0], "Case": q["case_id"], "Claim": nice(q.get("claim_reason")).capitalize(),
               "AI suggests": float(q["proposed_refund"]) if q.get("proposed_refund") is not None else None,
               "Why it's here": ", ".join(explain((q.get("escalation_reason") or "").split("; "), short=True)),
               "Tier": q.get("tier")} for q, d in zip(queue, dues)]
    pick = st.dataframe(qtable, hide_index=True, width="stretch", on_select="rerun", selection_mode="single-row",
                        key="queue_table", height=min(38 + 35 * len(qtable), 640),
                        column_config={"AI suggests": st.column_config.NumberColumn(format="$%.2f",
                                                                                    help="Total refund the AI suggests"),
                                       "Tier": st.column_config.NumberColumn(width="small"),
                                       "Why it's here": st.column_config.TextColumn(width="large")})
    sel = pick.selection.rows if pick and pick.selection else []
    if sel and sel[0] < len(queue):
        st.session_state["open_case"] = ids[sel[0]]
        st.rerun()
    st.stop()

# ---- one case, on its own screen
dues = [due_text(q.get("sla_due")) for q in queue]
idx = ids.index(st.session_state["open_case"])


def step(delta: int) -> None:
    st.session_state["open_case"] = ids[(idx + delta) % len(ids)]


def back_to_queue() -> None:
    st.session_state["open_case"] = None
    st.session_state.pop("queue_table", None)       # clear the row selection so the list doesn't reopen it


n1, n2, n3, n4, n5 = st.columns([1.4, 1, 1, 1.6, 1.6], vertical_alignment="center")
n1.button("← Review queue", on_click=back_to_queue, type="primary", width="stretch",
          help="Back to the list of cases waiting for a decision.")
n2.button("◀ Previous", on_click=step, args=(-1,), width="stretch", disabled=len(ids) < 2)
n3.button("Next ▶", on_click=step, args=(1,), width="stretch", disabled=len(ids) < 2)
n4.caption(f"Case **{idx + 1}** of **{len(ids)}** waiting")
qrow = queue[idx]
case_id = qrow["case_id"]
n5.button("📖 Ask the policy", key="to-policy", on_click=go, args=("policy",),
          kwargs={"pol_case": case_id}, width="stretch", help="Opens the policy assistant under this case's version.")

data = api("GET", f"/review/cases/{case_id}")
case, cf = data["case"], data["case_file"] or {}
proposal = cf.get("proposal")
policy = cf.get("policy") or {}
pol_lines = {ln["return_line_id"]: ln for ln in policy.get("lines", [])}
due, due_cls = dues[idx]
tier = case.get("tier") or cf.get("tier")
total = sum(float(ln.get("refund_amount") or 0) for ln in (proposal or {}).get("lines", []))
claim = nice(qrow.get("claim_reason") or (cf.get("intake_facts") or {}).get("claimed_issue"))
checks = {rid: line_checks(p) for rid, p in pol_lines.items()}
flags = sum(state in ("warn", "bad") for cs in checks.values() for state, _ in cs)


def act(action: str, flash_text: str, **extra) -> None:
    try:
        api("POST", f"/review/cases/{case_id}/action",
            json={"reviewer_id": reviewer, "action": action, "note": st.session_state.get(f"note-{case_id}", ""),
                  **extra})
    except httpx.HTTPStatusError as exc:
        st.error(f"Not submitted: {exc.response.json().get('detail', str(exc))}")
        return
    except httpx.HTTPError as exc:
        st.error(f"Couldn't reach the API: {exc}")
        return
    st.session_state.pop(f"editing-{case_id}", None)
    st.session_state["flash"] = flash_text
    st.rerun()


# ------------------------------------------------------------------ the case: header
st.markdown(f"""<div class="rg-card"><div class="rg-head">
<span class="rg-id">{e(case_id)}</span>
<span><span class="rg-badge t{tier or 3}">Tier {e(str(tier or '–'))}</span><span class="rg-badge {due_cls}">{e(due)}</span>
<span class="rg-badge neutral">{e(claim or 'claim')}</span>
{'<span class="rg-badge bad">⚠ manipulation attempt</span>' if cf.get('manipulation_flagged') else ''}</span>
<span class="rg-sub">Order {e(case['order_id'])}</span>
</div></div>""", unsafe_allow_html=True)

PATTERN = {"serial_returning": "serial returning", "wardrobing": "wardrobing (worn, then returned)",
           "false_not_received": "false not-received claims", "other": "another pattern", "none": "no pattern"}


def investigation_panel(inv: dict | None) -> None:
    """The abuse investigator's findings. Shown only when it ran; it never changed the AI's proposal."""
    if not inv or inv.get("status") != "done":
        return
    head = (f"Abuse investigation: {e(PATTERN.get(inv.get('pattern'), nice(inv.get('pattern'))))}, "
            f"{e(inv.get('abuse_signal', ''))} signal")
    ev = "".join(f"<li>{e(x['fact'])} <span class='rg-small'>({e(x['source'])})</span></li>"
                 for x in inv.get("evidence", []))
    st.markdown(f"<div class='rg-why'><b>{head}</b><div>{e(inv.get('summary') or '')}</div>"
                + (f"<ul>{ev}</ul>" if ev else "") + "</div>", unsafe_allow_html=True)
    st.caption(f"An AI agent checked this customer's earlier claims and deliveries ({inv.get('tool_calls', 0)} "
               "lookups). It can only send a case to you; the proposal below is unchanged. Decide on the "
               "evidence, as for any case.")


left, right = st.columns([3, 2], gap="large")
with left:
    st.markdown('<div id="sec-why"></div>', unsafe_allow_html=True)
    reasons = cf.get("escalation_reasons") or [case.get("escalation_reason") or ""]
    plain = explain([r for r in reasons if r])
    st.markdown('<div class="rg-why"><b>Why this case needs you</b><ul>'
                + "".join(f"<li>{e(p)}</li>" for p in plain)
                + f'</ul><details><summary>System detail</summary>{e("; ".join(reasons))}</details></div>',
                unsafe_allow_html=True)
    investigation_panel(cf.get("investigation"))
    if cf.get("manipulation_flagged"):
        st.error("The customer's note tried to give the AI instructions. It was ignored and the AI only saw a "
                 "cleaned summary. Decide on the evidence as usual.")

    facts = cf.get("intake_facts") or {}
    st.markdown("<div class='rg-label'>The customer says</div>"
                f"<div class='rg-say'>{e(facts.get('sanitized_summary') or 'No summary available.')}"
                + ("<br><span class='rg-small'>They are asking for an exception to the policy.</span>"
                   if facts.get("requests_policy_exception") else "") + "</div>", unsafe_allow_html=True)

    st.markdown("<div id='sec-suggest'></div><div class='rg-label'>The AI suggests</div>", unsafe_allow_html=True)
    if not proposal:
        st.info("The AI made no suggestion. Use **Change the decision** to write one, or reject the claim.")
    else:
        kinds = {ln["resolution"] for ln in proposal["lines"]}
        headline = RESOLUTION[next(iter(kinds))][0] if len(kinds) == 1 and next(iter(kinds)) in RESOLUTION \
            else "Mixed outcome"
        st.markdown(f"<div class='rg-total'>{e(headline)} · {money(total)} "
                    f"<span class='rg-small' style='font-weight:400'>of {money(policy.get('total_max_refundable'))}"
                    f" refundable</span></div>", unsafe_allow_html=True)
        st.markdown("".join(line_card(ln, pol_lines.get(ln["return_line_id"], {})) for ln in proposal["lines"]),
                    unsafe_allow_html=True)
        if proposal.get("overall_rationale"):
            st.caption("Overall: " + proposal["overall_rationale"])

with right:
    st.markdown('<div id="sec-decision"></div>', unsafe_allow_html=True)
    with st.container(border=True):
        st.markdown("#### Your decision")
        st.text_area("Note for the audit log", key=f"note-{case_id}", height=90,
                     placeholder="Why you decided this way (optional, kept in the audit trail)")
        if st.button(f"✅ Approve: pay {money(total)}" if proposal else "✅ Approve", type="primary",
                     disabled=not proposal, width="stretch", key=f"approve-{case_id}"):
            act("approve", f"{case_id} approved. The refund and item handling are queued, "
                           "and the customer will get a message.")
        st.caption("Accepts the AI's suggestion exactly as shown." if proposal else "There is no suggestion to approve.")
        if st.button("✏️ Change the decision", width="stretch", key=f"edit-{case_id}"):
            st.session_state[f"editing-{case_id}"] = True
        st.caption("Set your own outcome and amount per item. Checked against policy first.")
        if not cf.get("customer_reply") and case.get("status") == "awaiting_review":
            with st.popover("❓ Ask the customer", width="stretch"):
                st.markdown("**Ask the customer one question?**")
                st.caption("You can ask once per case. Write the question in the note above. The customer has 7 days "
                           "to reply; after that you decide on the evidence you have.")
                if st.button("Send the question", key=f"ask-{case_id}"):
                    act("request_info", f"{case_id}: question sent. The case is on hold until the customer replies "
                                        "or 7 days pass.")
        if cf.get("customer_reply"):
            st.info("Customer's reply: " + cf["customer_reply"])
        elif cf.get("info_outcome") == "no_reply":
            st.warning("The customer did not reply within 7 days. Decide on the evidence you hold.")
        with st.popover("⛔ Reject the claim", width="stretch"):
            st.markdown("**Deny every item with no refund?**")
            st.caption("The customer will be told the claim was declined. Add a note above saying why.")
            if st.button("Yes, reject the claim", key=f"reject-{case_id}", type="primary"):
                act("reject", f"{case_id} rejected. The customer will be notified.")

    with st.container(border=True):
        st.markdown("**At a glance**")
        risk = (cf.get("risk") or {}).get("score")
        conf = cf.get("confidence")
        rows = [("Fraud risk", "–" if risk is None else
                 f"{float(risk):.2f} · {'high' if float(risk) > .7 else 'medium' if float(risk) > .2 else 'low'}"),
                ("AI confidence", "–" if conf is None else
                 f"{conf:.2f} · {'above' if conf >= CONFIDENCE_THRESHOLD else 'below'} the 0.75 bar"),
                ("Policy checks", "all clear" if not flags else f"{flags} to look at"),
                ("Refundable", money(policy.get("total_max_refundable")))]
        st.markdown("".join(f"<div class='rg-glance'><span>{e(k)}</span><b>{e(v)}</b></div>" for k, v in rows),
                    unsafe_allow_html=True)
        st.caption("Details are in the **Checks & scores** tab below.")

# ------------------------------------------------------------------ change the decision (form)
if st.session_state.get(f"editing-{case_id}"):
    base = {ln["return_line_id"]: ln for ln in (proposal or {}).get("lines", [])}
    ids = list(pol_lines) or list(base)
    with st.form(f"edit-form-{case_id}"):
        st.markdown("#### Change the decision")
        st.caption("Pick an outcome for each item. A full refund pays the item's refundable maximum and a denial "
                   "pays nothing; the amount is used for partial refunds. Your version is checked against the "
                   "return policy before anything runs: if it breaks a rule, the case comes back here with the reason.")
        new_lines = []
        for rid in ids:
            p, b = pol_lines.get(rid, {}), base.get(rid, {})
            cap = float(p.get("max_refundable") or b.get("refund_amount") or 0)
            st.markdown(f"**{e(p.get('sku') or rid)}** <span class='rg-small'>· {e(p.get('category', ''))} · "
                        f"{e(rid)} · up to {money(cap)} refundable</span>", unsafe_allow_html=True)
            c1, c2, c3 = st.columns([2, 1.4, 2.4])
            res0 = b.get("resolution") if b.get("resolution") in EDIT_RESOLUTIONS else "full_refund"
            res = c1.selectbox("Outcome", EDIT_RESOLUTIONS, index=EDIT_RESOLUTIONS.index(res0),
                               format_func=lambda r: RESOLUTION[r][0], key=f"res-{case_id}-{rid}")
            amt = c2.number_input("Partial refund ($)", min_value=0.0, max_value=max(cap, 0.0),
                                  value=min(float(b.get("refund_amount") or 0), cap), step=1.0, format="%.2f",
                                  key=f"amt-{case_id}-{rid}")
            disp0 = b.get("disposition") if b.get("disposition") in DISPOSITION else "restock"
            disp = c3.selectbox("What happens to the item", list(DISPOSITION), index=list(DISPOSITION).index(disp0),
                                format_func=lambda d: DISPOSITION[d].capitalize(), key=f"disp-{case_id}-{rid}")
            c4, c5 = st.columns([1.6, 4.2])
            code = c4.text_input("Denial reason (if denying)", value=b.get("denial_reason_code") or "",
                                 placeholder="e.g. condition_inconsistent", key=f"code-{case_id}-{rid}")
            why = c5.text_input("Reason for this item", value=b.get("rationale") or "", max_chars=500,
                                key=f"why-{case_id}-{rid}")
            new_lines.append({"return_line_id": rid, "resolution": res,
                              "refund_amount": round(cap if res == "full_refund" else 0.0 if res == "deny" else amt, 2),
                              "disposition": disp, "denial_reason_code": (code.strip() or None) if res == "deny" else None,
                              "rationale": why.strip(), "evidence_ids": b.get("evidence_ids") or p.get("evidence_ids") or []})
        overall = st.text_area("Overall reason", value=(proposal or {}).get("overall_rationale", ""), max_chars=1200,
                               height=80, key=f"overall-{case_id}")
        s1, s2, _ = st.columns([1.3, 1, 3])
        submitted = s1.form_submit_button("Submit my decision", type="primary", width="stretch")
        cancelled = s2.form_submit_button("Cancel", width="stretch")
    if cancelled:
        st.session_state.pop(f"editing-{case_id}", None)
        st.rerun()
    if submitted:
        missing = [ln["return_line_id"] for ln in new_lines if ln["resolution"] == "deny" and not ln["denial_reason_code"]]
        partial0 = [ln["return_line_id"] for ln in new_lines
                    if ln["resolution"] == "partial_refund" and ln["refund_amount"] <= 0]
        if missing:
            st.error("Add a denial reason for: " + ", ".join(missing))
        elif partial0:
            st.error("Enter an amount above $0 for the partial refund on: " + ", ".join(partial0))
        else:
            act("edit", f"Your decision for {case_id} was submitted. If it breaks a policy rule, "
                        "the case comes back to the queue with the reason.",
                edited_decision={"lines": new_lines, "overall_rationale": overall.strip(), "self_rating": 1.0})

# ------------------------------------------------------------------ supporting detail
st.markdown('<div id="sec-details"></div>', unsafe_allow_html=True)
t_checks, t_ask, t_similar, t_history = st.tabs(
    ["🔎 Checks & scores", "💬 Ask about this case", "📚 Similar past cases", "🕒 History & raw evidence"])

with t_checks:
    c1, c2, c3 = st.columns([1.3, 1, 1], gap="large")
    with c1:
        st.markdown("**Policy checks**")
        st.caption(f"Judged against the claim ({claim or 'unknown'}).")
        if not checks:
            st.caption("No policy result recorded.")
        for rid, cs in checks.items():
            p = pol_lines[rid]
            st.markdown(f"<div class='rg-small' style='margin-top:8px'><b>{e(p.get('sku') or rid)}</b> · {e(rid)}</div>"
                        + "".join(f"<div class='rg-check'><span>{ICON[s]}</span><span>{e(t)}</span></div>"
                                  for s, t in cs), unsafe_allow_html=True)
        if policy.get("ambiguity_reasons"):
            st.caption("Why the rules alone can't settle it: " + "; ".join(policy["ambiguity_reasons"]))
    with c2:
        st.markdown("**Fraud-risk score**")
        risk = cf.get("risk") or {}
        if risk.get("score") is None:
            st.caption("Unavailable.")
        else:
            rs = float(risk["score"])
            st.markdown(f"<span style='font-size:28px;font-weight:800'>{rs:.2f}</span> "
                        f"<span class='rg-small'>{'high' if rs > .7 else 'medium' if rs > .2 else 'low'}"
                        f" (a person decides above 0.7)</span>{meter(rs, good=False)}", unsafe_allow_html=True)
            st.caption("Why: " + ("; ".join(risk.get("reasons", [])) or "no reasons given."))
    with c3:
        st.markdown("**AI confidence**")
        conf = cf.get("confidence")
        if conf is None:
            st.caption("Not scored.")
        else:
            verdict = "above the 0.75 bar" if conf >= CONFIDENCE_THRESHOLD else "below the 0.75 bar"
            st.markdown(f"<span style='font-size:28px;font-weight:800'>{conf:.2f}</span> "
                        f"<span class='rg-small'>{verdict}</span>{meter(conf)}", unsafe_allow_html=True)
            parts = cf.get("confidence_parts") or {}
            st.markdown("".join(f"<div class='rg-row' title='{e(PARTS.get(k, (k, k))[1])}'>"
                                f"<span>{e(PARTS.get(k, (nice(k),))[0])}</span>{meter(v)}<span>{float(v):.2f}</span></div>"
                                for k, v in parts.items()), unsafe_allow_html=True)
            if tier == 3:
                st.caption("Tier 3 cases always go to a person, whatever this score says.")
            else:
                st.caption("The lowest part usually explains a low score. Hover a row for what it measures.")

with t_ask:
    st.markdown("**The AI's summary of the case**")
    st.write(cf.get("summary") or "—")
    st.divider()
    st.caption("Questions about **this case** only. Questions about the policy itself go to the "
               "**Ask the policy** page in the sidebar. For example \"Why 50% and not 70%?\" or \"What does the inspection say about the "
               "box?\" The AI only explains, using the same masked case file. It can't change anything: you decide.")
    for qa in [a["detail"] for a in data["audit"] if a["event"] == "reviewer_question"]:
        with st.chat_message("user"):
            st.markdown(f"**{e(qa.get('reviewer', ''))}:** {e(qa.get('question', ''))}")
        with st.chat_message("assistant"):
            st.markdown(e(qa.get("answer", "")))
            if qa.get("facts_used"):
                st.caption("Based on: " + ", ".join(qa["facts_used"]))
    with st.form(f"ask-{case_id}", clear_on_submit=True):
        q1, q2 = st.columns([5, 1], vertical_alignment="bottom")
        question = q1.text_input("Your question", max_chars=500, placeholder="Why this amount?")
        if q2.form_submit_button("Ask", width="stretch") and question.strip():
            try:
                with st.spinner("Asking the AI..."):
                    api("POST", f"/review/cases/{case_id}/ask",
                        json={"reviewer_id": reviewer, "question": question.strip()}, timeout=60)
                st.rerun()
            except httpx.HTTPStatusError as exc:
                st.error(exc.response.json().get("detail", str(exc)))
            except httpx.HTTPError as exc:
                st.error(f"Couldn't reach the AI: {exc}")

KIND_LABEL = {"to_deny": "Denied instead", "from_deny": "Refunded instead of denied",
              "resolution": "Different outcome", "amount_down": "Lower amount", "amount_up": "Higher amount",
              "no_proposal": "AI made no proposal"}


def review_patterns_panel(case_id: str) -> None:
    """Reviewer-correction memory: how people handled cases like this. The AI never sees it."""
    try:
        pat = api("GET", f"/review/cases/{case_id}/review-patterns")
    except httpx.HTTPError:
        st.caption("Reviewer history isn't available right now.")
        return
    st.markdown("**What reviewers did on cases like this**")
    same, broad = pat["same_pattern"], pat["same_reason"]
    pattern_text = " · ".join(nice(p) for p in pat["pattern_key"].split("|"))
    st.markdown(f"Same claim and items ({e(pattern_text)}): **{e(same['headline'])}**", unsafe_allow_html=True)
    st.markdown(f"Same claim reason, any items: {e(broad['headline'])}", unsafe_allow_html=True)
    seeded = same["sources"].get("eval_seed", 0) + broad["sources"].get("eval_seed", 0)
    if seeded:
        st.caption("Includes cases seeded from eval runs, where the reference labels stand in for reviewers. "
                   "A real review of the same case replaces its seed.")
    examples = same["examples"] or broad["examples"]
    if examples:
        with st.expander(f"Recent changes ({len(examples)})"):
            st.dataframe([{"Case": x["case_id"], "AI proposed": x["ai"], "Reviewer decided": x["reviewer"],
                           "Change": KIND_LABEL.get(x["kind"], nice(x["kind"])),
                           "From": "eval labels" if x["source"] == "eval_seed" else "reviewer",
                           "Note": x["note"]} for x in examples], hide_index=True, width="stretch")
    if pat.get("fallback"):
        st.warning(f"No reviews under policy {pat['policy_version']} (this case's version) yet. Showing reviews "
                   f"from policy {pat['shown_version']}, whose rules may differ from this case's.")
        version = ""
    elif pat.get("policy_version"):
        version = f"Counts only reviews under policy {pat['policy_version']}, the version this case runs on. "
    else:
        version = ""
    st.caption(f"{version}The AI never sees this. Patterns reach it only through a new policy or prompt version.")
    st.divider()


with t_similar:
    review_patterns_panel(case_id)
    st.caption("For reference only: resolved cases with the same claim reason, from other customers. "
               "The AI never sees these and they don't change its suggestion.")
    try:
        sim = api("GET", f"/review/cases/{case_id}/similar")
    except httpx.HTTPError as exc:
        sim = {"status": "unavailable", "reason": str(exc), "cases": []}
    if sim["status"] != "ok":
        st.info(f"Not available: {sim.get('reason', sim['status'])}.")
    elif not sim["cases"]:
        st.info("No close precedents yet. They build up as real cases are resolved.")
    else:
        spick = st.dataframe(
            [{"Case": p["case_id"], "Similarity": float(p["similarity"]),
              "Outcome": RESOLUTION.get(p["resolution"], (nice(p["resolution"]),))[0],
              "Refund": float(p["refund_amount"]), "Decided by": "AI" if p["decided_by"] == "system" else "Person",
              "Denial reason": nice(p["denial_reason_code"]), "Resolved": str(p["resolved_at"])[:10]}
             for p in sim["cases"]], hide_index=True, width="stretch", on_select="rerun",
            selection_mode="single-row", key=f"sim-{case_id}",
            column_config={"Similarity": st.column_config.ProgressColumn(format="%.2f", min_value=0, max_value=1),
                           "Refund": st.column_config.NumberColumn(format="$%.2f")})
        ssel = spick.selection.rows if spick and spick.selection else []
        if not ssel:
            st.caption("Select a row to read that case's facts and reasoning.")
        else:
            p = sim["cases"][ssel[0]]
            st.text(p["facts"])
            if p["rationale"]:
                st.caption(f"Reasoning: {p['rationale']}")

with t_history:
    tl, ev = st.columns(2, gap="large")
    with tl:
        st.markdown("**What happened so far**")
        st.markdown('<div class="rg-tl">' + "".join(
            f"<div><b>{e(nice(a['event']).capitalize())}</b> <span class='rg-small'>"
            f"{e(str(a['at'])[:16].replace('T', ' '))}</span>"
            f"<br><span class='rg-small'>{e(json.dumps(a.get('detail') or {})[:160])}</span></div>"
            for a in data["audit"]) + "</div>", unsafe_allow_html=True)
    with ev:
        st.markdown("**Raw evidence**")
        for item in data["evidence"]:
            tags = (" · stale" if item.get("stale") else "") + (" · missing" if item.get("missing") else "")
            with st.expander(f"{item['source']}{tags}"):
                st.json(item.get("payload") or {}, expanded=True)
