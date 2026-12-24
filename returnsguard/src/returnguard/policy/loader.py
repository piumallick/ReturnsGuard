"""Versioned policy config (BR-11). Rules change by adding a YAML version, never by editing code."""

from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path

import yaml

POLICY_DIR = Path(__file__).parent


@lru_cache(maxsize=8)
def load_policy(version: str | None = None) -> dict:
    """The policy rules. With no version, the active one (POLICY_VERSION, default v4.1)."""
    if version is None:
        from returnguard.config import get_settings
        version = get_settings().policy_version
    path = POLICY_DIR / f"policy_{version}.yaml"
    with open(path, encoding="utf-8") as f:
        rules = yaml.safe_load(f)
    _check(rules)
    return rules


def _check(rules: dict) -> None:
    for key in ("policy_version", "return_window_days", "restocking_fee_rate", "tiers", "confidence_threshold"):
        if key not in rules:
            raise ValueError(f"policy is missing '{key}'")
    t = rules["tiers"]
    if not (0 < t["tier1_max_amount"] <= t["tier2_max_amount"]):
        raise ValueError("tier amounts must satisfy 0 < tier1 <= tier2")
    if not (0 <= t["tier1_max_risk"] <= t["tier2_max_risk"] <= 1):
        raise ValueError("tier risks must satisfy 0 <= tier1 <= tier2 <= 1")
    rate = rules.get("partial_refund_rate")
    if rate is not None and not (0 < float(rate) < 1):
        raise ValueError("partial_refund_rate must be between 0 and 1")
    ud = rules.get("unconfirmed_damage")
    if ud is not None:
        if ud not in UNCONFIRMED_OUTCOMES:
            raise ValueError(f"unconfirmed_damage must be one of {sorted(UNCONFIRMED_OUTCOMES)}")
        if rate is None:
            raise ValueError(f"unconfirmed_damage: {ud} needs partial_refund_rate")
    if is_v4(rules):
        _check_v4(rules)


UNCONFIRMED_OUTCOMES = {"partial_refund", "higher_of_partial_or_changed_mind"}
FAULTS = {"buyer", "merchant", "carrier", "evidence"}


def is_v4(rules: dict) -> bool:
    """Policy v4 and later carry reason codes with fault, loop limits and the complete always-human list.
    Decided by what the file contains, not by its name, so engine code never compares version strings."""
    return "reason_codes" in rules


def _check_v4(rules: dict) -> None:
    """The v4 blocks repeat numbers the engine reads under their v3 names. They must agree, so one file can't
    say $75 in one place and $100 in another."""
    t, same = rules["tiers"], []
    pairs = [("tiers.tier_1.claim_total_below", t["tier_1"]["claim_total_below"], t["tier1_max_amount"]),
             ("tiers.tier_1.risk_below", t["tier_1"]["risk_below"], t["tier1_max_risk"]),
             ("tiers.tier_2.claim_total_max", t["tier_2"]["claim_total_max"], t["tier2_max_amount"]),
             ("tiers.tier_2.risk_max", t["tier_2"]["risk_max"], t["tier2_max_risk"]),
             ("confidence.threshold", rules["confidence"]["threshold"], rules["confidence_threshold"]),
             ("review.sla_hours", rules["review"]["sla_hours"], rules["review_sla_hours"]),
             ("item_wait.timeout_days", rules["item_wait"]["timeout_days"], rules["park_timeout_days"]),
             ("fault_rules...rate", rules["fault_rules"]["unconfirmed_merchant_or_carrier_claim"]["rate"],
              rules["partial_refund_rate"])]
    same = [f"{name} ({a}) disagrees with its v3-named key ({b})" for name, a, b in pairs if a != b]
    if same:
        raise ValueError("; ".join(same))
    for code, spec in rules["reason_codes"].items():
        if code != "legacy_aliases" and spec.get("fault") not in FAULTS:
            raise ValueError(f"reason code {code}: fault must be one of {sorted(FAULTS)}")
    for old, new in rules["reason_codes"].get("legacy_aliases", {}).items():
        if new not in rules["reason_codes"]:
            raise ValueError(f"legacy alias {old} points to unknown reason code {new}")
    if rules["budget"]["hard_cap_per_case"] < rules["budget"]["avg_target_per_case"]:
        raise ValueError("budget.hard_cap_per_case must be at least avg_target_per_case")
    w = rules["confidence"]["weights"]
    if set(w) != {"evidence_completeness", "agreement"} or abs(sum(w.values()) - 1) > 1e-6:
        raise ValueError("confidence.weights must be evidence_completeness and agreement, summing to 1")


def policy_versions() -> list[str]:
    """Every policy version on disk, oldest first, e.g. ["v1", "v2", "v3", "v4.1"]."""
    return sorted((f.stem.removeprefix("policy_") for f in POLICY_DIR.glob("policy_*.yaml")), key=version_key)


def version_key(v: str) -> float:
    """Order versions numerically: v3 < v4 < v4.1 < v5 (a plain digit-strip would read v4.1 as 41)."""
    m = re.match(r"v?(\d+)(?:\.(\d+))?", v)
    return int(m.group(1)) + (int(m.group(2)) / 1000 if m and m.group(2) else 0) if m else 0.0


def canonical_reason(rules: dict, reason: str) -> str:
    """The reason code the policy uses for a claim reason (RC-LEGACY-01: 'damaged' is read as defect_doa)."""
    if not is_v4(rules):
        return reason
    codes = rules["reason_codes"]
    return codes.get("legacy_aliases", {}).get(reason) or ("remorse" if reason == "late_return" else reason)


def reason_fault(rules: dict, reason: str) -> str | None:
    """buyer / merchant / carrier / evidence for a reason code (RC-FAULT-01); None before policy v4."""
    spec = rules.get("reason_codes", {}).get(canonical_reason(rules, reason)) if is_v4(rules) else None
    return spec.get("fault") if spec else None


def case_version(state: dict) -> str | None:
    """The policy version a case is pinned to, so a case finishes on the version it started with.
    Order: the pinned field, then the version stamped on the engine's result, then the case's policy
    evidence (checkpoints from before pinning existed). None means the active version."""
    if state.get("policy_version"):
        return state["policy_version"]
    if (state.get("policy") or {}).get("policy_version"):
        return state["policy"]["policy_version"]
    ev = (state.get("evidence") or {}).get(f"{state.get('case_id')}:policy") or {}
    return (ev.get("payload") or {}).get("policy_version")


def case_policy(state: dict) -> dict:
    """The rules for this case: its pinned version, or the active one for a case not yet pinned."""
    return load_policy(case_version(state))


def policy_json(version: str | None = None) -> str:
    return json.dumps(load_policy(version), sort_keys=True)
