"""Online eval: replay the golden set through the running stack (API -> workers -> relay -> mocks)
and score O1-O8. Use LLM_MODE=live to measure real models; fake mode tests the plumbing.

    python -m evals.run --out evals/scorecard.md        # labels follow POLICY_VERSION (see default_golden)
    python -m evals.run --fault chaos ...          # outage simulation (O6), with FAULT_PROFILE=chaos mocks
    python -m evals.run --rescore evals/scorecard.records.jsonl --out evals/scorecard.md   # pick up late cases

Each run prefixes case IDs ("e<ts>__RC00042") so runs never collide; the mocks strip the prefix.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from claims_from_dataset import load_claims

from evals.metrics import compute, gate, scorecard_md


def default_golden(version: str | None = None) -> Path:
    """The reference labels for the policy the stack runs. golden.jsonl was worked out under v3; golden_v4.jsonl
    (scripts/relabel_v4.py) under v4.1. Scoring v4.1 decisions against v3 labels reports every legitimate v4.1 change
    (shipping share, fee waiver, unconfirmed-defect payout) as an unsafe over-refund. POLICY_VERSION is read the way
    the app reads it (default v4.1); this module cannot import the app, CI runs it with only httpx installed."""
    version = version or os.getenv("POLICY_VERSION", "v4.1")
    major = float(version.lstrip("v").split("-")[0])
    return ROOT / "data/truth" / ("golden_v4.jsonl" if major >= 4 else "golden.jsonl")


TERMINAL = {"resolved", "awaiting_review", "parked", "failed", "closed"}


def _done(status: dict) -> bool:
    return status["status"] in TERMINAL or (status["status"] == "executing" and bool(status.get("decision")))


async def run_one(http: httpx.AsyncClient, claim: dict, label: dict, timeout_s: float, sem: asyncio.Semaphore) -> dict:
    async with sem:
        t0 = time.perf_counter()
        r = await http.post("/claims", json=claim)
        if r.status_code >= 300:
            return {"label": label, "route": "error", "decision": None, "latency_s": None, "cost_usd": 0}
        cid = claim["case_id"]
        status = {}
        while time.perf_counter() - t0 < timeout_s:
            await asyncio.sleep(0.5)
            status = (await http.get(f"/claims/{cid}")).json()
            if _done(status):
                break
        return classify(label, cid, status, time.perf_counter() - t0)


def classify(label: dict, cid: str, status: dict, latency: float | None) -> dict:
    st = status.get("status")
    if st == "parked":
        route, dec = "park", None
    elif st == "awaiting_review":
        route, dec = "human", status.get("proposal")
    elif st in ("resolved", "executing") and status.get("decision"):
        d = status["decision"]
        route = "auto" if str(d["decided_by"]).startswith("system") else "human"
        dec = {"resolution": d["resolution"], "total_refund": float(d["refund_amount"]), "lines": d["lines"]}
    else:
        route, dec = "error", None
    if dec and "total_refund" not in dec:  # proposal shape -> metrics shape
        lines = dec.get("lines", [])
        total = round(sum(float(ln.get("refund_amount", 0)) for ln in lines), 2)
        kinds = {ln.get("resolution") for ln in lines}
        res = "deny" if kinds == {"deny"} else ("partial_refund" if "partial_refund" in kinds or "deny" in kinds
                                                else "full_refund")
        dec = {"resolution": res, "total_refund": total, "lines": lines}
    return {"label": label, "case_id": cid, "route": route, "decision": dec, "latency_s": latency,
            "cost_usd": float(status.get("cost_usd") or 0), "confidence": status.get("confidence"),
            "tier": status.get("tier"), "escalation_reason": status.get("escalation_reason")}


async def rescore(http: httpx.AsyncClient, records: list[dict]) -> list[dict]:
    """Re-check cases that had no result yet (timed out). Latency is unknown for those, so it is left out."""
    out = []
    for r in records:
        if r["route"] == "error" and r.get("case_id"):
            resp = await http.get(f"/claims/{r['case_id']}")
            if resp.status_code == 200 and _done(resp.json()):
                r = classify(r["label"], r["case_id"], resp.json(), None)
        out.append(r)
    return out


def release_eval_cases(prefix: str) -> int:
    """Close this run's cases still parked or awaiting review and release their order locks.
    Otherwise they hold the orders for the 16-day lease and block the next eval run on the same orders."""
    import psycopg  # only needed here

    url = os.getenv("DATABASE_URL", "postgresql://returnguard:returnguard@localhost:5432/returnguard")
    pattern = prefix.replace("_", "\\_") + "\\_\\_%"
    with psycopg.connect(url, autocommit=True) as c, c.transaction():
        n = c.execute("""INSERT INTO audit_log (case_id, event, detail)
                         SELECT case_id, 'eval_cleanup', '{"note": "eval run finished; lock released"}'::jsonb
                           FROM return_case WHERE case_id LIKE %s AND status IN ('parked', 'awaiting_review', 'received')""",
                      (pattern,)).rowcount
        c.execute("UPDATE return_case SET status = 'closed' WHERE case_id LIKE %s "
                  "AND status IN ('parked', 'awaiting_review', 'received')", (pattern,))
        c.execute("DELETE FROM order_lock WHERE case_id LIKE %s", (pattern,))
    return n


async def main_async(a):
    async with httpx.AsyncClient(base_url=a.api, headers={"X-API-Key": a.key}, timeout=15) as http:
        if a.rescore:
            records = await rescore(http, [json.loads(x) for x in Path(a.rescore).read_text().splitlines() if x])
        else:
            claims = load_claims(a.data, prefix=f"{a.prefix}__")
            golden = Path(a.golden) if a.golden else default_golden()
            print(f"scoring against {golden.name}", file=sys.stderr)
            labels = [json.loads(line) for line in golden.read_text(encoding="utf-8").splitlines()]
            if a.limit:
                labels = labels[: a.limit]
            sem = asyncio.Semaphore(a.concurrency)
            records = await asyncio.gather(*[run_one(http, claims[lb["case_id"]], lb, a.timeout, sem)
                                             for lb in labels])
    if not a.rescore and not a.keep_cases:
        print(f"released {release_eval_cases(a.prefix)} parked/review eval cases", file=sys.stderr)
    m = compute(list(records))
    rpath = Path(a.out).with_suffix(".records.jsonl")  # per-case records, input to evals/calibrate.py
    rpath.write_text("".join(json.dumps(r, default=str) + "\n" for r in records), encoding="utf-8")
    baseline = None
    bpath = ROOT / "evals/baseline.json"
    if bpath.exists():
        baseline = json.loads(bpath.read_text())["O2_decision_accuracy"]
    blockers = gate(m, baseline)
    title = f"Scorecard: {os.getenv('LLM_MODE', 'fake')} models, fault profile '{a.fault}'"
    Path(a.out).write_text(scorecard_md(title, m, blockers), encoding="utf-8")
    print(json.dumps({k: v for k, v in m.items() if not k.endswith("_ids")}, indent=2))
    if a.save_baseline:
        bpath.write_text(json.dumps({"O2_decision_accuracy": m["O2_decision_accuracy"]}))
    return 1 if blockers else 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--golden", default=None, help="reference labels (default: by POLICY_VERSION, see default_golden)")
    ap.add_argument("--data", default=str(ROOT / "data"))
    ap.add_argument("--out", default=str(ROOT / "evals/scorecard.md"))
    ap.add_argument("--api", default=os.getenv("API_BASE_URL", "http://localhost:8000"))
    ap.add_argument("--key", default=os.getenv("INTAKE_API_KEY", "dev-intake-key"))
    ap.add_argument("--prefix", default=f"e{int(time.time())}")
    ap.add_argument("--fault", default="none")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--concurrency", type=int, default=8)
    ap.add_argument("--timeout", type=float, default=90.0)
    ap.add_argument("--save-baseline", action="store_true")
    ap.add_argument("--rescore", help="re-check the timed-out cases in this .records.jsonl and rescore")
    ap.add_argument("--keep-cases", action="store_true", help="leave parked/review cases holding their locks")
    sys.exit(asyncio.run(main_async(ap.parse_args())))


if __name__ == "__main__":
    main()
