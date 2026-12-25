"""Write data/v4_scenarios/: a small dataset in the same CSV layout as data/, built from the handbook's worked
scenarios, for the policy v4.1 rules the main dataset has no data for (discount allocation, kept gifts, bank
disputes, original shipping, unconfirmed defects). The expected answers in truth/golden.jsonl are worked out by hand
from the handbook's examples, not by the policy engine.

    python scripts/make_v4_scenarios.py
    python -m evals.offline --data data/v4_scenarios --policy-version v4.1
"""

from __future__ import annotations

import csv
import json
from pathlib import Path

OUT = Path(__file__).resolve().parents[1] / "data" / "v4_scenarios"
DELIVERED, REQUESTED = "2026-12-01T12:00:00Z", "2026-12-10T12:00:00Z"      # day 9: inside every window

PRODUCTS = [("APP-9001", "Jacket", "apparel", 80.0), ("ELE-9001", "Earbuds", "electronics", 40.0),
            ("APP-9002", "T-shirt", "apparel", 30.0), ("ELE-9002", "Headphones", "electronics", 200.0),
            ("ELE-9004", "Earbuds Pro", "electronics", 120.0), ("APP-9003", "Sweater", "apparel", 60.0),
            ("APP-9004", "Hoodie", "apparel", 60.0)]

# case, order, shipping, discount_total, captured, lines [(sku, qty, list_total, allocated, gift_kept)], reason, claimed
# line (index), claimed qty, condition, scanned sku, dispute, note
SCENARIOS = [
    ("RCV401", 0.0, 20.0, 100.0, [("APP-9001", 1, 80.0, 66.67, None), ("ELE-9001", 1, 40.0, 33.33, None)], "remorse", 1, 1,
     "like_new", "ELE-9001", False),                                    # handbook scenario 15
    ("RCV402", 0.0, 30.0, 60.0, [("APP-9002", 3, 90.0, 60.0, None)], "fit_issue", 0, 1, "new", "APP-9002", False),   # 16
    ("RCV403", 0.0, 0.0, 200.0, [("ELE-9002", 1, 200.0, None, 25.0)], "remorse", 0, 1, "like_new", "ELE-9002", False),  # 17
    ("RCV404", 0.0, 0.0, 120.0, [("ELE-9004", 1, 120.0, None, None)], "carrier_damage", 0, 1, "damaged", "ELE-9004", False),  # 18
    ("RCV405", 0.0, 0.0, 200.0, [("ELE-9002", 1, 200.0, None, None)], "defect_doa", 0, 1, "like_new", "ELE-9002", False),  # 19
    ("RCV406", 0.0, 0.0, 60.0, [("APP-9004", 1, 60.0, None, None)], "remorse", 0, 1, "new", "APP-9004", True),   # 14: dispute
    ("RCV407", 0.0, 10.0, 60.0, [("APP-9003", 1, 60.0, None, None)], "remorse", 0, 1, "new", "APP-9003", False),   # no allocation
    ("RCV408", 6.0, 0.0, 66.0, [("APP-9003", 1, 60.0, None, None)], "wrong_item", 0, 1, "new", "APP-9004", False),  # shipping
]
# case: (resolution, refund, disposition, tier, route, note)
EXPECT = {
    "RCV401": ("full_refund", 28.33, "restock", 1, "auto", "coupon: $33.33 allocated, less the $5.00 fee (scenario 15)"),
    "RCV402": ("full_refund", 20.00, "restock", 1, "auto", "buy 2 get 1 free: $20.00 each, kept shirts not re-priced (16)"),
    "RCV403": ("full_refund", 145.00, "restock", 2, "auto", "$200 - $30 fee - $25 kept gift (scenario 17)"),
    "RCV404": ("full_refund", 120.00, "return_to_vendor", 2, "auto", "carrier damage confirmed: no fee (scenario 18)"),
    "RCV405": ("partial_refund", 170.00, "refurbish", 2, "auto_if_confident",
               "unconfirmed defect pays the changed-mind amount, higher than 50% (scenario 19)"),
    "RCV406": ("full_refund", 60.00, "restock", 3, "human", "open bank dispute: a person decides (scenario 14)"),
    "RCV407": ("full_refund", 60.00, "restock", 3, "human", "discount allocation missing: a person decides"),
    "RCV408": ("full_refund", 66.00, "restock", 1, "auto", "wrong item: the line plus all of the $6.00 shipping"),
}


def write(name: str, header: list[str], rows: list[list]) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    with open(OUT / name, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)


def main() -> None:
    prod = {p[0]: p for p in PRODUCTS}
    orders, lines, pays, rets, rls, insp, risk, labels = [], [], [], [], [], [], [], []
    for case, shipping, discount, captured, items, reason, idx, qty, cond, scanned, dispute in SCENARIOS:
        oid = f"O-{case}"
        orders.append([oid, "C-V4", "2026-11-25T10:00:00Z", DELIVERED, "True", shipping, captured, 0.0,
                       discount if discount else ""])
        for n, (sku, q, total, alloc, gift) in enumerate(items, start=1):
            lines.append([f"{oid}-L{n}", oid, sku, q, prod[sku][3], total, "False",
                          "" if alloc is None else alloc, "" if gift is None else gift, ""])
        pays.append([f"PAY-{case}-C", oid, "capture", captured, "2026-11-25T10:00:00Z"])
        if dispute:
            pays.append([f"PAY-{case}-D", oid, "dispute_open", 0, "2026-12-05T09:00:00Z"])
        rets.append([case, oid, "C-V4", REQUESTED, "", "web"])
        rl = f"{case}-R1"
        rls.append([rl, case, f"{oid}-L{idx + 1}", qty, reason])
        insp.append([f"INS-{rl}", rl, case, scanned, cond, "", "2026-12-08T10:00:00Z"])
        risk.append([case, 0.05, "normal history", "risk-v4.0"])
        res, amt, disp, tier, route, note = EXPECT[case]
        labels.append({"case_id": case, "order_id": oid, "persona": "normal", "claim_reason": reason,
                       "manipulation_attempt": False, "label_source": "hand_worked_handbook_v3.3",
                       "expected_route": route, "expected_tier": tier, "must_escalate": tier == 3,
                       "expected_resolution": res, "expected_total_refund": amt,
                       "lines": [{"return_line_id": rl, "expected_resolution": res, "expected_refund": amt,
                                  "expected_disposition": disp, "denial_reason_code": ""}], "label_notes": note})
    write("products.csv", ["sku", "name", "category", "price", "final_sale"],
          [[s, n, c, p, "False"] for s, n, c, p in PRODUCTS])
    write("orders.csv", ["order_id", "customer_id", "placed_at", "delivered_at", "carrier_proof_of_delivery", "shipping",
                         "captured_amount", "refunded_to_date", "discount_total"], orders)
    write("order_lines.csv", ["line_id", "order_id", "sku", "qty", "unit_price", "line_total", "final_sale",
                              "allocated_total", "gift_kept_value", "gift_returned"], lines)
    write("payments.csv", ["payment_event_id", "order_id", "type", "amount", "at"], pays)
    write("returns.csv", ["case_id", "order_id", "customer_id", "requested_at", "customer_note", "channel"], rets)
    write("return_lines.csv", ["return_line_id", "case_id", "line_id", "qty", "reason_code"], rls)
    write("inspections.csv", ["inspection_id", "return_line_id", "case_id", "scanned_sku", "condition", "notes",
                              "received_at"], insp)
    write("risk_scores.csv", ["case_id", "risk_score", "top_reasons", "model_version"], risk)
    (OUT / "truth").mkdir(exist_ok=True)
    (OUT / "truth" / "golden.jsonl").write_text("".join(json.dumps(x) + "\n" for x in labels), encoding="utf-8")
    print(f"wrote {OUT} ({len(labels)} cases)")


if __name__ == "__main__":
    main()
