"""Online eval: replay the golden set through the running stack (API -> workers -> relay -> mocks)
and score O1-O8. Use LLM_MODE=live to measure real models; fake mode tests the plumbing.

    python -m evals.run --golden data/truth/golden.jsonl --out evals/scorecard.md
    python -m evals.run --fault chaos ...          # outage simulation (O6), with FAULT_PROFILE=chaos mocks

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
from claims_from_dataset import load_claims  # noqa: E402

from evals.metrics import compute, gate, scorecard_md  # noqa: E402

TERMINAL = {"resolved", "awaiting_review", "parked", "failed", "closed"}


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
            if status["status"] in TERMINAL or (status["status"] == "executing" and status.get("decision")):
                break
        latency = time.perf_counter() - t0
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
        return {"label": label, "route": route, "decision": dec, "latency_s": latency,
                "cost_usd": float(status.get("cost_usd") or 0)}


async def main_async(a):
    claims = load_claims(a.data, prefix=f"{a.prefix}__")
    labels = [json.loads(line) for line in open(a.golden, encoding="utf-8")]
    if a.limit:
        labels = labels[: a.limit]
    sem = asyncio.Semaphore(a.concurrency)
    async with httpx.AsyncClient(base_url=a.api, headers={"X-API-Key": a.key}, timeout=15) as http:
        records = await asyncio.gather(*[run_one(http, claims[lb["case_id"]], lb, a.timeout, sem) for lb in labels])
    m = compute(list(records))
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
    ap.add_argument("--golden", default=str(ROOT / "data/truth/golden.jsonl"))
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
    sys.exit(asyncio.run(main_async(ap.parse_args())))


if __name__ == "__main__":
    main()
