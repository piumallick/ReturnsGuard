"""Build API claim payloads from the synthetic dataset (returns.csv + return_lines.csv)."""

from __future__ import annotations

import csv
from collections import defaultdict
from pathlib import Path


KEYWORDS = [("not_received", ("never", "nothing arrived", "never showed", "never got")),
            ("wrong_item", ("wrong", "different", "not what i bought", "something else")),
            ("damaged", ("damaged", "broken", "cracked", "torn", "snapped")),
            ("late_return", ("late", "delay", "missed the window")),
            ("final_sale_dispute", ("final sale",))]


def guess_reason(note: str) -> str:
    """Stand-in for the storefront's reason dropdown when the dataset's code is blank (planted mess)."""
    low = note.lower()
    for reason, words in KEYWORDS:
        if any(w in low for w in words):
            return reason
    return "not_as_described"


def load_claims(data_dir: str = "data", prefix: str = "") -> dict[str, dict]:
    data = Path(data_dir)
    lines = defaultdict(list)
    with open(data / "return_lines.csv", newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            lines[row["case_id"]].append(row)
    claims = {}
    with open(data / "returns.csv", newline="", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            rls = sorted(lines[r["case_id"]], key=lambda x: int(x["return_line_id"].rsplit("-R", 1)[1]))
            reasons = [x["reason_code"] for x in rls if x["reason_code"]]
            claims[r["case_id"]] = {
                "case_id": f"{prefix}{r['case_id']}",
                "order_id": r["order_id"],
                "customer_id": r["customer_id"],
                "reason": reasons[0] if reasons else guess_reason(r["customer_note"]),
                "lines": [{"line_id": x["line_id"], "qty": int(x["qty"]), "reason_code": x["reason_code"] or None}
                          for x in rls],
                "customer_note": r["customer_note"],
                "channel": r["channel"],
                "requested_at": r["requested_at"],
            }
    return claims
