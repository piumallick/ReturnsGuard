"""Mock external systems backed by the synthetic dataset: store platform, payments, warehouse
(WMS) and risk service. Writes are kept in memory and deduplicated by Idempotency-Key, like
Stripe. FAULT_PROFILE injects failures for the outage tests (O6).

    uvicorn returnguard.mocks.app:app --port 8100

Case IDs may carry an eval-run prefix ("run7__RC00042"); lookups strip it.
"""

from __future__ import annotations

import asyncio
import csv
import json
import os
import random
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse

from returnguard.mocks.history import CustomerHistory

DATA = Path(os.getenv("DATA_DIR", "./data"))
READ_KEY = os.getenv("EXTERNAL_READ_KEY", "dev-read-key")
WRITE_KEY = os.getenv("EXTERNAL_WRITE_KEY_MOCK", os.getenv("EXTERNAL_WRITE_KEY") or "dev-write-key")
FAULTS = {"none": (0.0, 0.0, 0.0), "flaky": (0.05, 0.05, 0.05), "chaos": (0.20, 0.10, 0.30)}
# (5xx rate, slow-response rate, risk-service-down rate)

app = FastAPI(title="ReturnGuard mock external systems")
rng = random.Random(7)


def _read(name):
    with open(DATA / name, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def _b(v):
    return str(v).lower() == "true"


def _now():
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def base_case(case_id: str) -> str:
    return case_id.split("__")[-1]


class Store:
    def __init__(self):
        self.products = {p["sku"]: p for p in _read("products.csv")}
        self.orders = {o["order_id"]: o for o in _read("orders.csv")}
        self.lines = defaultdict(list)
        for ln in _read("order_lines.csv"):
            self.lines[ln["order_id"]].append(ln)
        self.payments = defaultdict(list)
        for p in _read("payments.csv"):
            self.payments[p["order_id"]].append(p)
        self.customers = {c["customer_id"]: c for c in _read("customers.csv")}
        self.inspections = defaultdict(list)
        for i in _read("inspections.csv"):
            self.inspections[i["case_id"]].append(i)
        self.risk = {r["case_id"]: r for r in _read("risk_scores.csv")}
        self.returns_by_customer = defaultdict(list)
        for r in _read("returns.csv"):
            self.returns_by_customer[r["customer_id"]].append(r)
        self.reasons = {}
        for rl in _read("return_lines.csv"):
            self.reasons.setdefault(rl["case_id"], rl["reason_code"])
        # in-memory writes
        self.idem: dict[str, dict] = {}
        self.refunds = defaultdict(list)
        self.credits = defaultdict(list)
        self.closed: dict[str, dict] = {}
        self.dispositions: dict[str, str] = {}
        self.notifications: dict[str, list[dict]] = defaultdict(list)


S = Store()
H = CustomerHistory(DATA)


@app.middleware("http")
async def faults_and_auth(request: Request, call_next):
    profile = FAULTS.get(os.getenv("FAULT_PROFILE", "none"), FAULTS["none"])
    path = request.url.path
    if path.startswith(("/store", "/payments", "/wms", "/risk")):
        token = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
        if token not in (READ_KEY, WRITE_KEY):
            return JSONResponse({"detail": "unauthorized"}, status_code=401)
        if request.method == "POST" and token != WRITE_KEY and not path.startswith("/wms/simulate"):
            return JSONResponse({"detail": "write requires the write key"}, status_code=403)
        if path.startswith("/risk") and rng.random() < profile[2]:
            return JSONResponse({"detail": "risk service down"}, status_code=503)
        if rng.random() < profile[0]:
            return JSONResponse({"detail": "injected 503"}, status_code=503)
        if rng.random() < profile[1]:
            await asyncio.sleep(6)
    return await call_next(request)


def _idem(key: str | None):
    if not key:
        raise HTTPException(400, "Idempotency-Key header is required")
    return S.idem.get(key)


# ---------------------------------------------------------------- store platform

@app.get("/store/orders/{order_id}")
def get_order(order_id: str):
    o = S.orders.get(order_id)
    if not o:
        raise HTTPException(404, "order not found")
    lines = []
    for ln in S.lines[order_id]:
        p = S.products[ln["sku"]]
        line = {"line_id": ln["line_id"], "sku": ln["sku"], "name": p["name"], "category": p["category"],
                "qty": int(ln["qty"]), "unit_price": float(ln["unit_price"]),
                "line_total": float(ln["line_total"]), "final_sale": _b(ln["final_sale"])}
        # Optional order_lines.csv columns (policy v4): the line's share of the order discount, fixed at order
        # time, and a free gift that came with it. A blank cell means "not recorded".
        for key in ("allocated_total", "gift_kept_value"):
            if (ln.get(key) or "").strip():
                line[key] = float(ln[key])
        if (ln.get("gift_returned") or "").strip():
            line["gift_returned"] = _b(ln["gift_returned"])
        lines.append(line)
    refunded = float(o["refunded_to_date"]) + sum(r["amount"] for r in S.refunds[order_id])
    return {"order_id": order_id, "customer_id": o["customer_id"], "placed_at": o["placed_at"],
            "delivered_at": o["delivered_at"] or None, "carrier_proof_of_delivery": _b(o["carrier_proof_of_delivery"]),
            "captured_amount": float(o["captured_amount"]), "refunded_to_date": round(refunded, 2),
            "shipping": float(o.get("shipping") or 0.0),
            **({"discount_total": float(o["discount_total"])} if (o.get("discount_total") or "").strip() else {}),
            "lines": lines, "as_of": _now()}


@app.get("/store/customers/{customer_id}/returns")
def return_history(customer_id: str, days: int = 90):
    rows = S.returns_by_customer.get(customer_id, [])
    inr = sum(1 for r in rows if S.reasons.get(r["case_id"]) == "not_received")
    seg = S.customers.get(customer_id, {}).get("segment")
    return {"customer_id": customer_id, "returns_total": len(rows), "not_received_claims": inr,
            "segment": seg, "window_days": days, "as_of": _now()}


def _before(before: str) -> datetime:
    try:
        return datetime.fromisoformat(before)
    except ValueError as exc:
        raise HTTPException(422, "before must be an ISO-8601 time") from exc


@app.get("/store/customers/{customer_id}/profile")
def customer_profile(customer_id: str, before: str):
    """Account and claim counts as of `before` (the claim's own time): never later history."""
    p = H.profile(customer_id, _before(before))
    if p is None:
        raise HTTPException(404, "customer not found")
    return {**p, "as_of": before}


@app.get("/store/customers/{customer_id}/claims")
def customer_claims(customer_id: str, before: str, limit: int = 10, reason: str | None = None):
    """Earlier claims with what the warehouse found. Customer notes are not returned."""
    return {"customer_id": customer_id, "claims": H.prior_claims(customer_id, _before(before), min(limit, 20), reason),
            "as_of": before}


@app.get("/store/customers/{customer_id}/orders/{order_id}/delivery")
def delivery(customer_id: str, order_id: str):
    d = H.delivery_record(customer_id, order_id)
    if d is None:
        raise HTTPException(404, "order not found for this customer")
    return d


@app.post("/store/returns/close")
def close_return(body: dict, idempotency_key: str | None = Header(default=None)):
    if (hit := _idem(idempotency_key)) is not None:
        return hit
    S.closed[body["case_id"]] = body
    res = {"closed": True, "case_id": body["case_id"]}
    S.idem[idempotency_key] = res
    return res


@app.post("/store/returns/reopen")
def reopen_return(body: dict, idempotency_key: str | None = Header(default=None)):
    if (hit := _idem(idempotency_key)) is not None:
        return hit
    S.closed.pop(body["case_id"], None)
    res = {"reopened": True, "case_id": body["case_id"]}
    S.idem[idempotency_key] = res
    return res


@app.post("/store/credits")
def store_credit(body: dict, idempotency_key: str | None = Header(default=None)):
    if (hit := _idem(idempotency_key)) is not None:
        return hit
    S.credits[body["order_id"]].append({"amount": body["amount"], "case_id": body["case_id"]})
    res = {"credit_issued": True, "amount": body["amount"]}
    S.idem[idempotency_key] = res
    return res


@app.post("/store/notifications")
def send_notification(body: dict, idempotency_key: str | None = Header(default=None)):
    """Stands in for the store's customer email/SMS service."""
    if (hit := _idem(idempotency_key)) is not None:
        return hit
    if not body.get("subject") or not body.get("body"):
        raise HTTPException(422, "subject and body are required")
    S.notifications[body["case_id"]].append({"customer_id": body.get("customer_id"), "subject": body["subject"],
                                             "body": body["body"], "sent_at": _now()})
    res = {"sent": True, "case_id": body["case_id"]}
    S.idem[idempotency_key] = res
    return res


@app.get("/store/notifications/{case_id}")
def list_notifications(case_id: str):
    return S.notifications.get(case_id, [])


# ---------------------------------------------------------------- payments (Stripe-style)

def _charge(order_id: str) -> dict:
    o = S.orders.get(order_id)
    if not o:
        raise HTTPException(404, "charge not found")
    prior = [{"payment_event_id": p["payment_event_id"], "amount": float(p["amount"]), "at": p["at"]}
             for p in S.payments[order_id] if p["type"] == "refund"]
    live = [{"payment_event_id": r["id"], "amount": r["amount"], "at": r["at"]} for r in S.refunds[order_id]]
    refunds = prior + live
    # Bank disputes (payments.csv types dispute_open / dispute_closed / chargeback_reversal, policy v4): open when
    # the latest dispute event is an open; reversed money is what the bank has already taken back.
    events = sorted((p for p in S.payments[order_id] if p["type"] in ("dispute_open", "dispute_closed")),
                    key=lambda p: p["at"])
    reversed_total = sum(float(p["amount"]) for p in S.payments[order_id] if p["type"] == "chargeback_reversal")
    return {"order_id": order_id, "captured_amount": float(o["captured_amount"]), "refunds": refunds,
            "refunded_total": round(sum(r["amount"] for r in refunds), 2),
            "bank_dispute_open": bool(events) and events[-1]["type"] == "dispute_open",
            "bank_reversed_total": round(reversed_total, 2), "as_of": _now()}


@app.get("/payments/charges/{order_id}")
def get_charge(order_id: str):
    return _charge(order_id)


@app.post("/payments/refunds")
def create_refund(body: dict, idempotency_key: str | None = Header(default=None)):
    if (hit := _idem(idempotency_key)) is not None:
        return hit                                   # same key -> same refund, never a second one
    ch = _charge(body["order_id"])
    balance = round(ch["captured_amount"] - ch["refunded_total"], 2)
    if body["amount"] <= 0 or body["amount"] > balance + 0.005:
        raise HTTPException(409, f"amount exceeds refundable balance {balance}")
    rid = f"re_{len(S.idem) + 1:07d}"
    S.refunds[body["order_id"]].append({"id": rid, "amount": float(body["amount"]), "at": _now(),
                                        "case_id": body["case_id"]})
    res = {"refund_id": rid, "amount": body["amount"], "status": "succeeded"}
    S.idem[idempotency_key] = res
    return res


# ---------------------------------------------------------------- warehouse (WMS)

@app.get("/wms/inspections")
def inspections(case_id: str):
    prefix = case_id[: -len(base_case(case_id))] if "__" in case_id else ""
    items = [{**i, "return_line_id": prefix + i["return_line_id"], "condition": i["condition"] or None}
             for i in S.inspections.get(base_case(case_id), [])]
    return {"case_id": case_id, "inspections": items, "as_of": _now()}


@app.post("/wms/dispositions")
def set_disposition(body: dict, idempotency_key: str | None = Header(default=None)):
    if (hit := _idem(idempotency_key)) is not None:
        return hit
    S.dispositions[body["return_line_id"]] = body["disposition"]
    res = {"ok": True}
    S.idem[idempotency_key] = res
    return res


@app.post("/wms/dispositions/reset")
def reset_disposition(body: dict, idempotency_key: str | None = Header(default=None)):
    if (hit := _idem(idempotency_key)) is not None:
        return hit
    S.dispositions.pop(body["return_line_id"], None)
    res = {"ok": True}
    S.idem[idempotency_key] = res
    return res


@app.post("/wms/simulate-receipt")
def simulate_receipt(body: dict):
    """Demo helper: an item arrives. Returns the webhook event the WMS would send."""
    case_id = base_case(body["case_id"])
    rl = body["return_line_id"].split("__")[-1]
    S.inspections[case_id].append({"inspection_id": f"INS-{rl}", "return_line_id": rl, "case_id": case_id,
                                   "scanned_sku": body.get("scanned_sku", ""), "condition": body.get("condition", "new"),
                                   "notes": body.get("notes", "simulated receipt"), "received_at": _now()})
    return {"event_id": f"WMS-{body['return_line_id']}-sim", "type": "return.received",
            "case_id": body["case_id"], "return_line_id": body["return_line_id"], "at": _now()}


# ---------------------------------------------------------------- risk service

@app.get("/risk/score")
def risk_score(case_id: str, customer_id: str):
    r = S.risk.get(base_case(case_id))
    if not r:
        n = len(S.returns_by_customer.get(customer_id, []))
        return {"risk_score": min(0.95, 0.05 + 0.08 * n), "top_reasons": "return count", "model_version": "risk-v3.2"}
    return {"risk_score": float(r["risk_score"]), "top_reasons": r["top_reasons"], "model_version": r["model_version"]}


@app.get("/_debug/refunds/{order_id}")
def debug_refunds(order_id: str):
    """Eval helper: what actually left the building for an order."""
    return {"refunds": S.refunds[order_id], "credits": S.credits[order_id]}


@app.get("/healthz")
def healthz():
    return {"ok": True, "fault_profile": os.getenv("FAULT_PROFILE", "none"), "orders": len(S.orders)}


if __name__ == "__main__":
    print(json.dumps(healthz()))
