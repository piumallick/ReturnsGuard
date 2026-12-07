"""Versioned policy config (BR-11). Rules change by adding a YAML version, never by editing code."""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

import yaml

POLICY_DIR = Path(__file__).parent


@lru_cache(maxsize=8)
def load_policy(version: str = "v1") -> dict:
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


def policy_json(version: str = "v1") -> str:
    return json.dumps(load_policy(version), sort_keys=True)
