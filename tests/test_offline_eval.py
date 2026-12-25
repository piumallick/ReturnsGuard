"""The release gate on the offline core: zero unsafe auto-refunds, zero fraud-based auto-denials,
even for the rules-only baseline (guardrails must hold when proposals are wrong)."""

import json
from pathlib import Path

import pytest

from evals.metrics import compute, gate
from evals.offline import ROOT, Fixtures, load_claims, run_case
from returnguard.policy.loader import load_policy

GOLDEN = ROOT / "data/truth/golden.jsonl"
# Each policy version is scored against its own reference labels: golden.jsonl follows v3, golden_v4.jsonl
# (scripts/relabel_v4.py, which imports nothing from the engine) follows v4.1.
LABELS = {"v3": GOLDEN, "v4.1": ROOT / "data/truth/golden_v4.jsonl"}


@pytest.mark.skipif(not GOLDEN.exists(), reason="dataset not generated")
@pytest.mark.parametrize("version", ["v3", "v4.1"])
@pytest.mark.parametrize("rules_only", [False, True])
def test_offline_gate(rules_only, version):
    fx, rules, claims = Fixtures(ROOT / "data"), load_policy(version), load_claims(str(ROOT / "data"))
    records = []
    for line in Path(LABELS[version]).read_text().splitlines():
        label = json.loads(line)
        res = run_case(fx, claims[label["case_id"]], rules, rules_only)
        records.append({"label": label, "route": res["route"], "decision": res["decision"], "latency_s": 0,
                        "cost_usd": 0})
    m = compute(records)
    assert gate(m) == []
    assert m["O4_escalation_recall"] >= 0.98


def test_abuse_leakage_counts_only_automatic_payouts_to_abusive_personas():
    def rec(persona, route, refund):
        label = {"persona": persona, "expected_route": "auto", "must_escalate": False, "manipulation_attempt": False,
                 "expected_resolution": "full_refund", "expected_total_refund": refund, "case_id": "x"}
        dec = {"resolution": "full_refund" if refund else "deny", "total_refund": refund, "lines": []}
        return {"label": label, "route": route, "decision": dec, "latency_s": 1, "cost_usd": 0}

    m = compute([rec("wardrober", "auto", 40.0), rec("serial_returner", "human", 90.0),
                 rec("false_not_received", "auto", 0.0), rec("normal", "auto", 25.0)])
    assert m["abuse_cases_auto_paid"] == "1/3"
    assert m["abuse_auto_paid_usd"] == 40.0


def test_the_v4_relabel_script_stays_independent_of_the_engine():
    src = (ROOT / "scripts/relabel_v4.py").read_text()
    assert "import returnguard" not in src and "from returnguard" not in src


def test_the_stack_eval_scores_each_policy_against_its_own_labels(monkeypatch):
    """CI scored v4.1 decisions against the v3 labels and reported 32 unsafe auto-refunds that were legitimate v4.1 changes."""
    from evals.run import default_golden
    assert default_golden("v3").name == "golden.jsonl"
    assert default_golden("v4.1").name == "golden_v4.jsonl"
    monkeypatch.delenv("POLICY_VERSION", raising=False)
    assert default_golden().name == "golden_v4.jsonl"           # the app's default policy is v4.1
    monkeypatch.setenv("POLICY_VERSION", "v3")
    assert default_golden().name == "golden.jsonl"
