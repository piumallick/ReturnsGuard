"""A customer's claim history as a store platform would report it, from the synthetic dataset.

Shared by the mock store API (mocks/app.py) and the offline eval, so both answer the abuse
investigator's questions the same way. Two rules hold for every answer:

- Only claims made BEFORE the given time count. History from after the claim would leak the future
  into the decision (and, in the eval, the answer key).
- The customer's own free-text notes are never returned. They are untrusted input; the investigator
  works from what the store, the carrier and the warehouse recorded.
"""

from __future__ import annotations

import csv
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path


def _read(data: Path, name: str) -> list[dict]:
    with open(data / name, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def _ts(v: str | None) -> datetime | None:
    return datetime.fromisoformat(v.replace("Z", "+00:00")) if v else None


class CustomerHistory:
    def __init__(self, data: Path | str):
        data = Path(data)
        self.customers = {c["customer_id"]: c for c in _read(data, "customers.csv")}
        self.orders = {o["order_id"]: o for o in _read(data, "orders.csv")}
        self.orders_by_customer: dict[str, list[dict]] = defaultdict(list)
        for o in self.orders.values():
            self.orders_by_customer[o["customer_id"]].append(o)
        self.claims_by_customer: dict[str, list[dict]] = defaultdict(list)
        for r in _read(data, "returns.csv"):
            self.claims_by_customer[r["customer_id"]].append(r)
        self.lines: dict[str, list[dict]] = defaultdict(list)
        for ln in _read(data, "return_lines.csv"):
            self.lines[ln["case_id"]].append(ln)
        self.inspections: dict[str, dict] = {i["return_line_id"]: i for i in _read(data, "inspections.csv")}

    def _before(self, customer_id: str, before: datetime) -> list[dict]:
        return sorted((r for r in self.claims_by_customer.get(customer_id, [])
                       if (_ts(r["requested_at"]) or before) < before),
                      key=lambda r: r["requested_at"], reverse=True)

    def profile(self, customer_id: str, before: datetime) -> dict | None:
        c = self.customers.get(customer_id)
        if c is None:
            return None
        claims = self._before(customer_id, before)
        orders = [o for o in self.orders_by_customer.get(customer_id, []) if (_ts(o["placed_at"]) or before) < before]
        created = _ts(c["created_at"])
        recent = [r for r in claims if _ts(r["requested_at"]) >= before - timedelta(days=90)]
        return {"customer_id": customer_id, "segment": c["segment"],
                "account_age_days": (before - created).days if created else None,
                "orders_before": len(orders), "claims_before": len(claims), "claims_last_90_days": len(recent),
                "claims_per_order": round(len(claims) / len(orders), 2) if orders else None}

    def prior_claims(self, customer_id: str, before: datetime, limit: int = 10, reason: str | None = None) -> list[dict]:
        out = []
        for r in self._before(customer_id, before):
            lines = self.lines.get(r["case_id"], [])
            if reason and not any(ln["reason_code"] == reason for ln in lines):
                continue
            o = self.orders.get(r["order_id"], {})
            out.append({
                "case_id": r["case_id"], "order_id": r["order_id"], "requested_at": r["requested_at"],
                "order_delivered": bool(o.get("delivered_at")),
                "lines": [{"reason_code": ln["reason_code"] or None,
                           "inspected_condition": (self.inspections.get(ln["return_line_id"]) or {}).get("condition")
                           or None,
                           "inspection_notes": (self.inspections.get(ln["return_line_id"]) or {}).get("notes") or None}
                          for ln in lines]})
            if len(out) >= limit:
                break
        return out

    def delivery_record(self, customer_id: str, order_id: str) -> dict | None:
        o = self.orders.get(order_id)
        if o is None or o["customer_id"] != customer_id:  # only this customer's own orders
            return None
        return {"order_id": order_id, "placed_at": o["placed_at"], "delivered_at": o["delivered_at"] or None,
                "carrier_proof_of_delivery": str(o["carrier_proof_of_delivery"]).lower() == "true"}
