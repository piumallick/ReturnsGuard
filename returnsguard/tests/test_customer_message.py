"""Customer outcome message: the check (CM rules), the template, and where the message is queued."""

import pytest

from returnguard import customer_message as cm
from returnguard.execution.effects import build_effects
from returnguard.guardrails.validator import validate_customer_message
from returnguard.models import CustomerMessage, Decision, MessageLine


def line(rid, res, amt, disp="restock", code=None):
    return {"return_line_id": rid, "resolution": res, "refund_amount": amt, "disposition": disp,
            "denial_reason_code": code, "rationale": "", "evidence_ids": ["e1"]}


MIXED = Decision(lines=[line("RC1-R1", "partial_refund", 54.64, "refurbish"),
                        line("RC1-R2", "deny", 0.0, "none", "outside_return_window")])
FULL = Decision(lines=[line("RC2-R1", "full_refund", 163.86, "liquidate")])
DENY = Decision(lines=[line("RC3-R1", "deny", 0.0, "none", "proof_of_delivery")])
CREDIT = Decision(lines=[line("RC4-R1", "store_credit", 40.0)])
LABELS = {"RC1-R1": "Apparel item 0055", "RC1-R2": "Footwear item 0084"}


def check(msg, decision):
    return validate_customer_message(msg, decision, method=cm.refund_method(decision))


def good(decision, body=None, subject="Your return"):
    return CustomerMessage(
        subject=subject, body=body or "Hello, here is your outcome. The Returns team", stated_total=decision.total_refund,
        stated_lines=[MessageLine(return_line_id=ln.return_line_id, resolution=ln.resolution,
                                  refund_amount=ln.refund_amount) for ln in decision.lines])


@pytest.mark.parametrize("decision", [MIXED, FULL, DENY, CREDIT])
def test_template_always_passes(decision):
    msg = cm.template("RC1", decision, LABELS)
    assert check(msg, decision).ok, check(msg, decision).errors


def test_template_states_amounts_and_reasons():
    body = cm.template("RC1", MIXED, LABELS).body
    assert "$54.64" in body and "Apparel item 0055" in body
    assert "return window had closed" in body
    assert "original payment method" in body


def test_refund_method_mirrors_effects():
    assert cm.refund_method(FULL) == "refund"
    assert cm.refund_method(CREDIT) == "store_credit"
    assert cm.refund_method(DENY) == "none"


def test_rejects_amount_not_decided():
    r = check(good(FULL, body="We refunded $200.00 to your card."), FULL)
    assert not r.ok and any("CM-03" in e for e in r.errors)


def test_rejects_wrong_total_and_line():
    msg = good(MIXED)
    msg.stated_total = 100.0
    msg.stated_lines[1] = MessageLine(return_line_id="RC1-R2", resolution="full_refund", refund_amount=45.2)
    errs = check(msg, MIXED).errors
    assert any("CM-02" in e for e in errs) and any("CM-01" in e for e in errs)


@pytest.mark.parametrize("text,rule", [
    ("As a goodwill gesture here is a voucher.", "CM-06"),
    ("Your refund will arrive within 3 business days.", "CM-06"),
    ("We made an exception for you.", "CM-06"),
    ("Our fraud team checked your risk score.", "CM-07"),
    ("Our AI reviewed your claim.", "CM-07"),
    ("Contact me at agent@example.com.", "CM-08"),
    ("Dear [NAME], thanks.", "CM-08"),
])
def test_rejects_promises_internal_terms_and_pii(text, rule):
    r = check(good(FULL, body=f"$163.86 refunded. {text}"), FULL)
    assert not r.ok and any(rule in e for e in r.errors), r.errors


def test_zero_refund_cannot_claim_money_back():
    r = check(good(DENY, body="Your payment has been refunded."), DENY)
    assert not r.ok and any("CM-04" in e for e in r.errors)


def test_store_credit_not_described_as_card_refund():
    r = check(good(CREDIT, body="$40.00 goes back to your original payment method."), CREDIT)
    assert not r.ok and any("CM-05" in e for e in r.errors)


def test_message_is_queued_last_after_the_refund():
    msg = {**cm.template("RC2", FULL).model_dump(mode="json"), "source": "template"}
    rows = build_effects("RC2", "O1", "D-1", FULL, {"RC2-R1"}, msg, "C1")
    assert [r["effect_type"] for r in rows] == ["set_disposition", "close_return", "refund", "notify_customer"]
    note = rows[-1]
    assert note["step_no"] > max(r["step_no"] for r in rows[:-1])
    assert note["payload"]["customer_id"] == "C1" and note["payload"]["body"] == msg["body"]
    assert len({r["idempotency_key"] for r in rows}) == len(rows)


def test_no_message_no_notify_effect():
    rows = build_effects("RC2", "O1", "D-1", FULL, {"RC2-R1"})
    assert "notify_customer" not in [r["effect_type"] for r in rows]
