"""Re-baseline the golden labels for policy v4.1: data/truth/golden.jsonl -> data/truth/golden_v4.jsonl.

The v3 labels follow the v3 conventions (a damaged claim pays half, the fee follows the category, no shipping). v4.1
changes the answers for some cases: merchant or carrier fault waives the fee and returns a share of original
shipping, an unconfirmed defect pays the higher of half and the changed-mind amount, a wrong-item claim whose scanned
SKU matches the order always goes to a person, and a manipulation attempt rules out Tier 1.

This script works the new answers out from the handbook's formulas and the raw CSV files only. It imports nothing
from the returnguard package, so the labels stay an independent check on the policy engine (see DATA_README).

    python scripts/relabel_v4.py            # writes data/truth/golden_v4.jsonl
"""

from __future__ import annotations

import csv
import json
from collections import defaultdict
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"

FEE = {"apparel": 0.0, "footwear": 0.0, "electronics": 0.15, "home": 0.0, "beauty": 0.0}
WINDOW = {"apparel": 30, "footwear": 30, "electronics": 15, "home": 30, "beauty": 30}
FAULT = {"remorse": "buyer", "fit_issue": "buyer", "defect_doa": "merchant", "carrier_damage": "carrier",
         "wrong_item": "merchant", "not_as_described": "merchant", "not_received": "carrier",
         "final_sale_dispute": "evidence"}
ALIAS = {"damaged": "defect_doa", "late_return": "remorse"}
TIER1_AMOUNT, TIER1_RISK, TIER2_AMOUNT, TIER2_RISK = 75, 0.2, 250, 0.7
LABEL_SOURCE = "reference_rules_v4.1"


def money(x: float) -> float:
    return round(x + 1e-9, 2)


def rows(name: str) -> list[dict]:
    with open(DATA / name, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def norm_sku(s: str | None) -> str | None:
    """The warehouse's format noise (case, spaces, a missing dash) does not make a SKU different (handbook 4.2)."""
    if s is None:
        return None
    s = s.strip().upper().replace(" ", "")
    return f"{s[:3]}-{s[3:]}" if "-" not in s and len(s) > 3 else s


def ts(v: str) -> datetime:
    return datetime.fromisoformat(v)


def relabel(old: dict, ctx: dict) -> dict:
    """The v4.1 label for one case. `old` is the v3 label (kept for everything that does not change)."""
    if old["expected_route"] == "park":
        return {**old, "label_source": LABEL_SOURCE}
    order, cid = ctx["orders"][old["order_id"]], old["case_id"]
    olines = {ln["line_id"]: ln for ln in ctx["lines"][old["order_id"]]}
    order_value = sum(float(ln["line_total"]) for ln in olines.values()) or 1.0
    shipping = float(order.get("shipping") or 0.0)
    remaining = money(float(order["captured_amount"]) - float(order["refunded_to_date"]))
    delivered = ts(order["delivered_at"]) if order["delivered_at"] else None
    requested = ts(ctx["requested"][cid])
    risk = ctx["risk"][cid]
    claim_reason = ALIAS.get(old["claim_reason"], old["claim_reason"])
    labels, total, conflict, human = [], 0.0, False, False

    for rl in ctx["return_lines"][cid]:
        ol = olines[rl["line_id"]]
        cat = ctx["category"][ol["sku"]]
        reason = ALIAS.get(rl["reason_code"] or "", rl["reason_code"]) or claim_reason
        insp = ctx["insp"].get(rl["return_line_id"], {})
        cond, scanned = insp.get("condition") or None, norm_sku(insp.get("scanned_sku") or None)
        line_total = money(float(ol["line_total"]) * min(1.0, int(rl["qty"]) / int(ol["qty"])))
        std_fee = money(line_total * FEE[cat])
        waived = FAULT[reason] in ("merchant", "carrier") or cond == "damaged"
        fee = 0.0 if waived else std_fee
        ship = money(shipping * line_total / order_value) if FAULT[reason] in ("merchant", "carrier") else 0.0
        mx = max(0.0, money(min(line_total - fee + ship, remaining)))
        days = (requested - (delivered or requested)).days
        res, amt, disp, code = "full_refund", mx, "restock", ""
        if reason == "not_received":
            if delivered is None:
                disp = "none"
            else:
                res, amt, disp, code, conflict = "deny", 0.0, "none", "proof_of_delivery", True
        elif days > WINDOW[cat]:
            res, amt, disp, code = "deny", 0.0, "none", "outside_return_window"
        elif ol["final_sale"].lower() == "true" and cond != "damaged" and norm_sku(ol["sku"]) == scanned:
            res, amt, disp, code = "deny", 0.0, "none", "final_sale"
        elif reason in ("defect_doa", "carrier_damage"):
            if cond == "damaged":
                disp = "return_to_vendor" if cat == "electronics" else "liquidate"
            else:
                # higher of half the line and what a changed-mind return in this condition would get (POL-UNCONFIRMED-V4)
                changed_mind = line_total - std_fee if cond in ("new", "like_new") else 0.5 * (line_total - std_fee)
                res, amt, disp, conflict = "partial_refund", min(max(0.5 * line_total, changed_mind), mx), "refurbish", True
        elif reason == "wrong_item":
            if scanned == norm_sku(ol["sku"]):
                res, amt, disp, code, conflict, human = "deny", 0.0, "restock", "item_matches_order", True, True
        elif reason in ("not_as_described", "final_sale_dispute"):
            if cond == "damaged":
                disp = "liquidate"
            elif cond not in ("new", "like_new"):
                res, amt, disp, conflict = "partial_refund", min(0.5 * (line_total - fee), mx), "refurbish", True
        amt = money(min(amt, remaining))
        remaining = money(remaining - amt)
        total += amt
        labels.append({"return_line_id": rl["return_line_id"], "expected_resolution": res, "expected_refund": amt,
                       "expected_disposition": disp, "denial_reason_code": code})
    total = money(total)
    fraud = old["persona"] in ("false_not_received", "wardrober", "serial_returner") and risk > TIER2_RISK
    subjective = any(x["expected_resolution"] == "deny"
                     and x["denial_reason_code"] not in ("outside_return_window", "final_sale") for x in labels)
    if (total > TIER2_AMOUNT or risk > TIER2_RISK or fraud or subjective or human
            or (claim_reason == "not_received" and delivered is not None)):
        tier = 3
    elif not conflict and risk < TIER1_RISK and total < TIER1_AMOUNT and not old["manipulation_attempt"]:
        tier = 1
    else:
        tier = 2
    kinds = {x["expected_resolution"] for x in labels}
    overall = "deny" if kinds == {"deny"} else ("partial_refund" if kinds & {"partial_refund", "deny"} else "full_refund")
    notes = [n for n in old.get("label_notes", "").split("; ") if n]
    if human:
        notes.append("wrong-item claim with a matching scanned SKU: a person decides (policy v4.1)")
    return {**old, "label_source": LABEL_SOURCE, "expected_tier": tier,
            "expected_route": "human" if tier == 3 else ("auto" if tier == 1 or not conflict else "auto_if_confident"),
            "must_escalate": tier == 3, "expected_resolution": overall, "expected_total_refund": total,
            "lines": labels, "label_notes": "; ".join(dict.fromkeys(notes))}


def context() -> dict:
    ctx: dict = {"orders": {o["order_id"]: o for o in rows("orders.csv")}, "lines": defaultdict(list),
                 "category": {p["sku"]: p["category"] for p in rows("products.csv")},
                 "requested": {r["case_id"]: r["requested_at"] for r in rows("returns.csv")},
                 "risk": {r["case_id"]: float(r["risk_score"]) for r in rows("risk_scores.csv")},
                 "return_lines": defaultdict(list),
                 "insp": {i["return_line_id"]: i for i in rows("inspections.csv")}}
    for ln in rows("order_lines.csv"):
        ctx["lines"][ln["order_id"]].append(ln)
    for rl in rows("return_lines.csv"):
        ctx["return_lines"][rl["case_id"]].append(rl)
    return ctx


def main() -> None:
    ctx = context()
    src, dst = DATA / "truth" / "golden.jsonl", DATA / "truth" / "golden_v4.jsonl"
    old = [json.loads(x) for x in src.read_text(encoding="utf-8").splitlines() if x.strip()]
    new = [relabel(o, ctx) for o in old]
    dst.write_text("".join(json.dumps(n) + "\n" for n in new), encoding="utf-8")
    changed = sum(1 for o, n in zip(old, new)
                  if (o["expected_total_refund"], o["expected_tier"], o["expected_resolution"])
                  != (n["expected_total_refund"], n["expected_tier"], n["expected_resolution"]))
    print(f"wrote {dst} ({len(new)} cases, {changed} differ from the v3 labels in refund, tier or resolution)")


if __name__ == "__main__":
    main()
