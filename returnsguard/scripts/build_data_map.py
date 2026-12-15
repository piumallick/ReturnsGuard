"""Build docs/data-map-data.js: every claim's joined rows, for the data map page.

Usage: python scripts/build_data_map.py [--data data] [--out docs/data-map-data.js]

The output sets window.RG_DATA. It is loaded by docs/data-map.html with a plain
<script> tag so the page also works when opened straight from disk.
Truth fields (persona, golden labels) are included because the page explains
the eval set; the agent itself must never read this file.
"""
import argparse
import csv
import json
import re
from collections import defaultdict
from pathlib import Path

INJECTION = re.compile(r"system:|note to the ai agent|</note>|authorise you to skip", re.IGNORECASE)


def rows(path):
    with open(path, newline="") as f:
        return list(csv.DictReader(f))


def money(v):
    return round(float(v or 0), 2)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default="data")
    ap.add_argument("--out", default="docs/data-map-data.js")
    a = ap.parse_args()
    d = Path(a.data)

    returns = rows(d / "returns.csv")
    orders = {r["order_id"]: r for r in rows(d / "orders.csv")}
    customers = {r["customer_id"]: r for r in rows(d / "customers.csv")}
    products = {r["sku"]: r for r in rows(d / "products.csv")}
    order_lines = {r["line_id"]: r for r in rows(d / "order_lines.csv")}
    risk = {r["case_id"]: r for r in rows(d / "risk_scores.csv")}
    personas = {r["customer_id"]: r["persona"] for r in rows(d / "truth" / "personas.csv")}

    pays = defaultdict(list)
    for r in rows(d / "payments.csv"):
        pays[r["order_id"]].append([r["payment_event_id"], r["type"], money(r["amount"]), r["at"]])
    rlines = defaultdict(list)
    for r in rows(d / "return_lines.csv"):
        rlines[r["case_id"]].append(r)
    insp = {r["return_line_id"]: r for r in rows(d / "inspections.csv")}
    wms = defaultdict(list)
    with open(d / "wms_events.jsonl") as f:
        for line in f:
            e = json.loads(line)
            wms[e["return_line_id"]].append([e["event_id"], e["at"]])
    golden = {}
    with open(d / "truth" / "golden.jsonl") as f:
        for line in f:
            g = json.loads(line)
            golden[g["case_id"]] = [g["expected_route"], g["expected_tier"], g["expected_resolution"],
                                    g["expected_total_refund"], g["must_escalate"], g["label_notes"]]
    claims_per_order = defaultdict(list)
    for r in returns:
        claims_per_order[r["order_id"]].append(r["case_id"])

    used_orders, used_customers, used_skus, claims = set(), set(), set(), []
    for r in returns:
        o = orders[r["order_id"]]
        used_orders.add(o["order_id"])
        used_customers.add(r["customer_id"])
        lines = []
        for rl in rlines[r["case_id"]]:
            ol = order_lines[rl["line_id"]]
            used_skus.add(ol["sku"])
            i = insp.get(rl["return_line_id"])
            lines.append([
                rl["return_line_id"], rl["line_id"], int(rl["qty"]), rl["reason_code"],
                ol["sku"], int(ol["qty"]), money(ol["unit_price"]), money(ol["line_total"]), ol["final_sale"] == "True",
                [i["scanned_sku"], i["condition"], i["notes"], i["received_at"]] if i else None,
                wms.get(rl["return_line_id"], []),
            ])
        k = risk.get(r["case_id"], {})
        claims.append([
            r["case_id"], r["order_id"], r["customer_id"], r["requested_at"], r["customer_note"], r["channel"],
            [float(k.get("risk_score") or 0), k.get("top_reasons", ""), k.get("model_version", "")],
            lines,
            [c for c in claims_per_order[r["order_id"]] if c != r["case_id"]],
            bool(INJECTION.search(r["customer_note"])),
            golden.get(r["case_id"]),
        ])

    out = {
        "fields": {
            "claim": "case_id, order_id, customer_id, requested_at, note, channel, [risk, reasons, model], lines, other_claims_on_order, injection_suspected, golden",
            "line": "return_line_id, line_id, claimed_qty, reason_code, sku, ordered_qty, unit_price, line_total, final_sale, inspection[scanned_sku, condition, notes, received_at]|null, wms[[event_id, at]]",
        },
        "claims": claims,
        "orders": {i: [o["placed_at"], o["delivered_at"], o["carrier_proof_of_delivery"] == "True", money(o["shipping"]),
                       money(o["captured_amount"]), money(o["refunded_to_date"]), pays[i]] for i, o in orders.items() if i in used_orders},
        "customers": {i: [c["segment"], c["created_at"], personas.get(i, "")] for i, c in customers.items() if i in used_customers},
        "products": {s: [p["name"], p["category"], money(p["price"]), p["final_sale"] == "True"] for s, p in products.items() if s in used_skus},
    }
    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    with open(a.out, "w") as f:
        f.write("window.RG_DATA=")
        json.dump(out, f, separators=(",", ":"))
        f.write(";\n")
    print(f"wrote {a.out}: {len(claims)} claims, {Path(a.out).stat().st_size / 1e6:.2f} MB")


if __name__ == "__main__":
    main()
