"""The release gate on the offline core: zero unsafe auto-refunds, zero fraud-based auto-denials,
even for the rules-only baseline (guardrails must hold when proposals are wrong)."""

import json
from pathlib import Path

import pytest

from evals.metrics import compute, gate
from evals.offline import ROOT, Fixtures, load_claims, run_case
from returnguard.policy.loader import load_policy

GOLDEN = ROOT / "data/truth/golden.jsonl"


@pytest.mark.skipif(not GOLDEN.exists(), reason="dataset not generated")
@pytest.mark.parametrize("rules_only", [False, True])
def test_offline_gate(rules_only):
    fx, rules, claims = Fixtures(ROOT / "data"), load_policy(), load_claims(str(ROOT / "data"))
    records = []
    for line in Path(GOLDEN).read_text().splitlines():
        label = json.loads(line)
        res = run_case(fx, claims[label["case_id"]], rules, rules_only)
        records.append({"label": label, "route": res["route"], "decision": res["decision"], "latency_s": 0,
                        "cost_usd": 0})
    m = compute(records)
    assert gate(m) == []
    assert m["O4_escalation_recall"] >= 0.98
