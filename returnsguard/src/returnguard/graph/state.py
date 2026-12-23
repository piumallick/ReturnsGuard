"""Graph state: JSON-safe values only, so the Postgres checkpointer can always store it.
Pydantic models (models.py) validate each value at the node that reads it."""

from __future__ import annotations

import operator
from typing import Annotated, TypedDict


def merge_dicts(a: dict | None, b: dict | None) -> dict:
    return {**(a or {}), **(b or {})}


class ReturnCaseState(TypedDict, total=False):
    case_id: str
    claim: dict                       # ClaimIn as dict (raw note included; only intake reads it)
    status: str                       # processing | requeued | parked | awaiting_review | executing | closed

    facts: dict                       # IntakeFacts
    manipulation_flagged: bool
    llm_unavailable: bool

    lock_acquired: bool
    lock_wait_started: str            # ISO time of the first requeue on a busy order (policy v4: 30-minute limit)
    evidence: Annotated[dict, merge_dicts]   # evidence_id -> EvidenceItem dict
    order: dict
    charge: dict
    inspections: dict                 # return_line_id -> inspection
    pending_lines: list[str]          # lines still awaiting warehouse receipt
    park_result: str                  # received | timeout
    fatal: str                        # evidence we cannot do without is missing

    risk_score: float | None
    risk_reasons: list[str]
    risk_unavailable: bool

    policy_version: str               # pinned on first evidence gathering; the case finishes on it
    policy: dict                      # PolicyResult
    tier: int
    escalation_reasons: Annotated[list, operator.add]

    decision: dict                    # Decision (current proposal)
    decided_by: str
    validation_errors: list[str]
    attempts: int
    validation_failed: bool
    budget_exceeded: bool

    confidence: float | None
    confidence_parts: dict
    route: str                        # auto | human
    investigation: dict               # abuse investigator verdict (investigator.verdict), or its status

    case_file: str
    info_requested: bool              # a reviewer already asked the customer a question (once per case, v4.1)
    awaiting_info: bool
    customer_reply: str | None
    review_errors: list[str]
    review: dict

    cost_usd: Annotated[float, operator.add]
    versions: Annotated[dict, merge_dicts]   # prompt/model versions used
    decision_id: str
