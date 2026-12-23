"""Typed contracts. Every LLM output and every API payload is validated against these.

The graph state itself is a TypedDict of JSON-safe values (see graph/state.py) so the
Postgres checkpointer can always serialise it; these models are used at each boundary.
"""

from __future__ import annotations

from datetime import datetime
from enum import Enum

from pydantic import BaseModel, Field, field_validator


class ClaimReason(str, Enum):
    # Policy v4+ reason codes (RC-FAULT-01). Each carries a fault in the policy file.
    remorse = "remorse"
    fit_issue = "fit_issue"
    defect_doa = "defect_doa"
    carrier_damage = "carrier_damage"
    # Older codes stay accepted: v1 to v3 cases use them, and v4 reads "damaged" as defect_doa (RC-LEGACY-01)
    # and "late_return" as a plain changed-mind claim (lateness is computed, never claimed).
    damaged = "damaged"
    wrong_item = "wrong_item"
    not_as_described = "not_as_described"
    late_return = "late_return"
    not_received = "not_received"
    final_sale_dispute = "final_sale_dispute"


class Resolution(str, Enum):
    full_refund = "full_refund"
    partial_refund = "partial_refund"
    store_credit = "store_credit"
    deny = "deny"


class Disposition(str, Enum):
    restock = "restock"
    refurbish = "refurbish"
    liquidate = "liquidate"
    return_to_vendor = "return_to_vendor"
    destroy = "destroy"
    none = "none"          # nothing came back (e.g. not received)


# ---------------------------------------------------------------- intake (API)

class ClaimLineIn(BaseModel):
    line_id: str = Field(min_length=1, max_length=64)
    qty: int = Field(ge=1, le=100)
    reason_code: ClaimReason | None = None


class ClaimIn(BaseModel):
    """FR-01. `customer_note` is untrusted free text and never reaches the reasoner raw."""
    case_id: str | None = Field(default=None, max_length=40, pattern=r"^[A-Za-z0-9_-]+$")
    order_id: str = Field(min_length=1, max_length=40)
    customer_id: str = Field(min_length=1, max_length=40)
    reason: ClaimReason
    lines: list[ClaimLineIn] = Field(min_length=1, max_length=20)
    customer_note: str = Field(default="", max_length=4000)
    channel: str = Field(default="web", max_length=20)
    requested_at: datetime | None = None     # when the customer filed; defaults to receipt time


# ---------------------------------------------------------------- small model output

class IntakeFacts(BaseModel):
    """FR-02 / FR-03. Structured facts extracted by the small model."""
    claimed_issue: ClaimReason
    key_facts: list[str] = Field(default_factory=list, max_length=6)
    requests_policy_exception: bool = False
    manipulation_detected: bool = False
    sanitized_summary: str = Field(default="", max_length=600)

    @field_validator("key_facts")
    @classmethod
    def _short(cls, v: list[str]) -> list[str]:
        return [f[:160] for f in v]


class InjectionVerdict(BaseModel):
    is_manipulation: bool
    reason: str = Field(default="", max_length=200)


# ---------------------------------------------------------------- evidence + policy

class EvidenceItem(BaseModel):
    evidence_id: str
    source: str
    payload: dict | None = None
    stale: bool = False
    missing: bool = False


class LineContext(BaseModel):
    """What the deterministic policy engine knows about one returned line."""
    return_line_id: str
    line_id: str
    sku: str
    category: str
    qty: int
    line_total: float
    final_sale: bool
    reason_code: str | None
    condition: str | None = None
    scanned_sku: str | None = None
    sku_matches: bool | None = None
    days_since_delivery: int | None = None
    window_days: int
    within_window: bool
    restocking_fee: float
    max_refundable: float
    # Policy v2+: the only amount the system may pay as a partial refund on this line (None under v1).
    partial_refund_amount: float | None = None
    # Policy v3+: the outcome policy sets for this line (e.g. partial_refund for a damaged claim the inspection
    # didn't confirm). The system must use it; a reviewer may decide otherwise.
    required_resolution: str | None = None
    objective_deny_code: str | None = None     # outside_return_window | final_sale
    # Policy v4+: who is at fault for the reason (buyer, merchant, carrier, evidence), a kept free gift's stated
    # value deducted from this line, and the discount-allocated line value the amount was worked from.
    fault: str | None = None
    gift_deduction: float = 0.0
    shipping_refund: float = 0.0          # v4+: this line's share of original shipping, included in max_refundable
    evidence_ids: list[str] = Field(default_factory=list)


class PolicyResult(BaseModel):
    policy_version: str
    lines: list[LineContext]
    order_refundable_balance: float
    total_max_refundable: float
    unambiguous: bool
    ambiguity_reasons: list[str] = Field(default_factory=list)
    # Policy v4+: facts that always send the case to a person (open bank dispute, missing discount allocation,
    # a wrong-item claim whose scanned SKU matches the order). Empty before v4.
    human_reasons: list[str] = Field(default_factory=list)
    bank_dispute_open: bool = False


# ---------------------------------------------------------------- decisions

class LineDecision(BaseModel):
    return_line_id: str
    resolution: Resolution
    refund_amount: float = Field(ge=0)
    disposition: Disposition
    denial_reason_code: str | None = None
    rationale: str = Field(default="", max_length=500)
    evidence_ids: list[str] = Field(default_factory=list)


class Decision(BaseModel):
    """FR-10: the reasoner's (or the fast path's) proposal. A proposal, never an action."""
    lines: list[LineDecision] = Field(min_length=1)
    overall_rationale: str = Field(default="", max_length=1200)
    self_rating: float = Field(default=0.5, ge=0, le=1)

    @property
    def total_refund(self) -> float:
        return round(sum(line.refund_amount for line in self.lines), 2)

    @property
    def overall_resolution(self) -> str:
        res = {line.resolution for line in self.lines}
        if res == {Resolution.deny}:
            return "deny"
        if Resolution.partial_refund in res or (Resolution.deny in res and len(res) > 1):
            return "partial_refund"
        if res == {Resolution.store_credit}:
            return "store_credit"
        return "full_refund"


class MessageLine(BaseModel):
    return_line_id: str
    resolution: Resolution
    refund_amount: float = Field(ge=0)


class CustomerMessage(BaseModel):
    """The message telling the customer the outcome. Checked by validate_customer_message before it is
    queued, so it can never state more than was decided."""
    subject: str = Field(max_length=120)
    body: str = Field(max_length=1200)
    stated_total: float = Field(ge=0)          # the refund total the message tells the customer
    stated_lines: list[MessageLine]            # what the message says happened to each line


class VoteLine(BaseModel):
    return_line_id: str
    resolution: Resolution
    refund_amount: float = Field(ge=0)


class ResampleVote(BaseModel):
    """Independent second opinion for the consistency check: resolution and amount per line."""
    lines: list[VoteLine]

    def as_vote(self) -> dict[str, dict]:
        return {ln.return_line_id: {"resolution": ln.resolution.value, "refund_amount": ln.refund_amount}
                for ln in self.lines}


class ValidationResult(BaseModel):
    ok: bool
    errors: list[str] = Field(default_factory=list)


class ReviewAction(BaseModel):
    """FR-14."""
    reviewer_id: str = Field(min_length=1, max_length=64)
    action: str = Field(pattern=r"^(approve|edit|reject|request_info)$")
    edited_decision: Decision | None = None
    note: str = Field(default="", max_length=1000)


class CustomerReply(BaseModel):
    """The customer's answer to a reviewer's question (policy v4.1, REV-ACTIONS). Untrusted text: it is masked and
    screened before a reviewer sees it, and no model reads it."""
    message: str = Field(min_length=1, max_length=2000)


class ReviewerQuestion(BaseModel):
    """A reviewer's question to the AI about a case in the queue. Advisory only: answering changes nothing."""
    reviewer_id: str = Field(min_length=1, max_length=64)
    question: str = Field(min_length=3, max_length=500)


class ReviewerAnswer(BaseModel):
    answer: str = Field(max_length=1500)
    facts_used: list[str] = Field(default_factory=list)   # line IDs, evidence IDs or case-file fields relied on


class AbuseSignal(str, Enum):
    none = "none"
    weak = "weak"
    strong = "strong"


class AbusePattern(str, Enum):
    none = "none"
    serial_returning = "serial_returning"
    wardrobing = "wardrobing"
    false_not_received = "false_not_received"
    other = "other"


class InvestigationEvidence(BaseModel):
    fact: str = Field(max_length=300)
    source: str = Field(max_length=20)   # "context" or a tool call id such as "T1"


class InvestigationOut(BaseModel):
    """The abuse investigator's verdict. Advisory and one-way: code reads it only to decide whether a
    case that would be paid automatically goes to a person instead. It never sets an outcome or an amount."""
    abuse_signal: AbuseSignal
    pattern: AbusePattern = AbusePattern.none
    evidence: list[InvestigationEvidence] = Field(default_factory=list, max_length=8)
    recommend_escalation: bool
    summary: str = Field(default="", max_length=600)
