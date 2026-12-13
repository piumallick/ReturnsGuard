"""Versioned policy config (BR-11). Rules change by adding a YAML version, never by editing code."""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

import yaml

POLICY_DIR = Path(__file__).parent


@lru_cache(maxsize=8)
def load_policy(version: str | None = None) -> dict:
    """The policy rules. With no version, the active one (POLICY_VERSION, default v3)."""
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
        if ud != "partial_refund":
            raise ValueError("unconfirmed_damage must be 'partial_refund'")
        if rate is None:
            raise ValueError("unconfirmed_damage: partial_refund needs partial_refund_rate")


def policy_versions() -> list[str]:
    """Every policy version on disk, e.g. ["v1", "v2", "v3"]."""
    return sorted(f.stem.removeprefix("policy_") for f in POLICY_DIR.glob("policy_*.yaml"))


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
