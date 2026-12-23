"""The policy document (docs/policy.md): keep its numbers in step with the policy files, and split it
into sections the policy assistant can retrieve and cite.

    python -m returnguard.policy.document           # rewrite the generated values table
    python -m returnguard.policy.document --check   # exit 1 if the document is out of date (CI)

Section headings carry a stable ID: "## POL-WINDOW: Return window" or "### R-01: Never refund ...".
A line "Applies: v2+" under a heading limits that section to those policy versions.
"""

from __future__ import annotations

import argparse
import hashlib
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

from returnguard.policy.loader import load_policy, policy_versions, version_key

DOC = Path(__file__).resolve().parents[3] / "docs" / "policy.md"
START, END = "<!-- values:start -->", "<!-- values:end -->"
CAT_START, CAT_END = "<!-- categories:start -->", "<!-- categories:end -->"
HEADING = re.compile(r"^(#{2,3}) ([A-Z][A-Z0-9]*(?:-[A-Z0-9]+)*): (.+?)\s*$")
APPLIES = re.compile(r"^Applies: v(\d+)\+\s*$", re.MULTILINE)


def _vkey(v: str) -> float:
    return version_key(v)


def values_table() -> str:
    versions = sorted(policy_versions(), key=_vkey)
    rules = {v: load_policy(v) for v in versions}
    cats = sorted(rules[versions[-1]]["return_window_days"])

    def row(label, fn):
        return f"| {label} | " + " | ".join(fn(rules[v]) for v in versions) + " |"

    t = lambda r, k: r["tiers"][k]
    lines = ["*Generated from the policy files.*", "",
             "| Setting | " + " | ".join(versions) + " |", "|---|" + "---|" * len(versions),
             row("Effective from", lambda r: str(r.get("effective_from", "")))]
    lines += [row(f"Return window: {c}", lambda r, c=c: f"{r['return_window_days'][c]} days") for c in cats]
    lines += [row(f"Restocking fee: {c}", lambda r, c=c: f"{round(float(r['restocking_fee_rate'][c]) * 100):g}%")
              for c in cats]
    lines += [
        row("Partial refund rate", lambda r: f"{round(float(r['partial_refund_rate']) * 100):g}%"
            if r.get("partial_refund_rate") is not None else "set by the AI"),
        row("Unconfirmed damage", lambda r: str(r["unconfirmed_damage"]).replace("_", " ")
            if r.get("unconfirmed_damage") else "AI decides"),
        row("Tier 1: amount below", lambda r: f"${t(r, 'tier1_max_amount'):g}"),
        row("Tier 1: risk below", lambda r: f"{t(r, 'tier1_max_risk'):g}"),
        row("Tier 2: amount up to", lambda r: f"${t(r, 'tier2_max_amount'):g}"),
        row("Tier 2: risk up to", lambda r: f"{t(r, 'tier2_max_risk'):g}"),
        row("Confidence threshold", lambda r: f"{r['confidence_threshold']:g}"),
        row("Evidence stale after", lambda r: f"{r['evidence_stale_after_hours']} hours"),
        row("Park timeout", lambda r: f"{r['park_timeout_days']} days"),
        row("Review SLA", lambda r: f"{r['review_sla_hours']} hours"),
    ]
    return "\n".join(lines)


def sku_prefix(category: str) -> str:
    """The catalogue's SKU convention: the first three letters of the category (ELE-0008 is electronics)."""
    return category[:3].upper()


def categories_table() -> str:
    from returnguard.policy.engine import damaged_disposition

    latest = max(policy_versions(), key=_vkey)
    r = load_policy(latest)
    lines = [f"*Generated from the policy files (newest version, {latest}).*", "",
             "| Category | SKU prefix | Return window | Restocking fee | Damaged item, rules-only path |",
             "|---|---|---|---|---|"]
    for c in sorted(r["return_window_days"]):
        lines.append(f"| {c} | `{sku_prefix(c)}-` | {r['return_window_days'][c]} days | "
                     f"{round(float(r['restocking_fee_rate'][c]) * 100):g}% | "
                     f"{damaged_disposition(c).replace('_', ' ')} |")
    return "\n".join(lines)


def _fill(text: str, start: str, end: str, body: str) -> str:
    a, b = text.index(start) + len(start), text.index(end)
    return text[:a] + "\n" + body + "\n" + text[b:]


def render(text: str) -> str:
    return _fill(_fill(text, START, END, values_table()), CAT_START, CAT_END, categories_table())


def category_prose_match(text: str) -> list[str]:
    """Every category in the newest policy has a CAT-<NAME> section that states its window and fee."""
    from returnguard.policy.engine import damaged_disposition

    r = load_policy(max(policy_versions(), key=_vkey))
    by_id = {s.id: s for s in sections(text)}
    out = []
    for c in sorted(r["return_window_days"]):
        sec = by_id.get(f"CAT-{c.upper()}")
        if sec is None:
            out.append(f"no section CAT-{c.upper()} for the category '{c}'")
            continue
        for phrase in (f"return window is {r['return_window_days'][c]} days",
                       f"restocking fee is {round(float(r['restocking_fee_rate'][c]) * 100):g}%",
                       f"`{sku_prefix(c)}-`", damaged_disposition(c).replace("_", " ")):
            if phrase not in sec.text:
                out.append(f"CAT-{c.upper()} no longer says '{phrase}'")
    return out


def prose_numbers_match(text: str) -> list[str]:
    """Numbers the prose states outright must match the active policy file."""
    r = load_policy()
    t = r["tiers"]
    expect = {
        f"above ${t['tier2_max_amount']:g}": "Tier 2 amount limit", f"above {t['tier2_max_risk']:g}": "Tier 2 risk limit",
        f"below ${t['tier1_max_amount']:g}": "Tier 1 amount limit", f"below {t['tier1_max_risk']:g}": "Tier 1 risk limit",
        f"below {r['confidence_threshold']:g}": "confidence threshold",
        f"({r['park_timeout_days']} days)": "park timeout", f"within {r['review_sla_hours']} hours": "review SLA",
        f"({r['evidence_stale_after_hours']} hours": "stale limit",
        f"electronics {round(float(r['restocking_fee_rate']['electronics']) * 100):g}%": "electronics fee",
    }
    if r.get("partial_refund_rate") is not None:
        expect[f"({round(float(r['partial_refund_rate']) * 100):g}%)"] = "partial refund rate"
    out = [f"the document no longer says '{s}' ({why})" for s, why in expect.items() if s not in text]
    return out + category_prose_match(text)


# ---------------------------------------------------------------- sections

@dataclass
class Section:
    id: str
    title: str
    parent: str                 # the enclosing "##" heading, for context
    text: str                   # the section body, without the heading
    min_version: float = 1        # "Applies: v2+" -> 2
    ids_mentioned: list[str] = field(default_factory=list)

    def applies_to(self, version: str | None) -> bool:
        return version is None or _vkey(version) >= self.min_version

    @property
    def search_text(self) -> str:
        return f"{self.id}: {self.title}\n{self.parent}\n{self.text}"


def sections(text: str | None = None) -> list[Section]:
    """One section per "##"/"###" heading that carries an ID. A "##" heading without an ID (a group such
    as "Intake") is kept as context for the sections under it."""
    text = text if text is not None else DOC.read_text(encoding="utf-8")
    out: list[Section] = []
    parent, cur, body = "", None, []

    def flush():
        if cur is not None:
            b = "\n".join(body).strip()
            m = APPLIES.search(b)
            out.append(Section(cur[0], cur[1], cur[2], APPLIES.sub("", b).strip(), int(m.group(1)) if m else 1))

    for line in text.splitlines():
        m = HEADING.match(line)
        if m:
            flush()
            cur, body = (m.group(2), m.group(3), parent), []
            if m.group(1) == "##":
                parent = m.group(3)
            continue
        if line.startswith("## "):
            flush()
            cur, body, parent = None, [], line[3:].strip()
            continue
        if cur is not None:
            body.append(line)
    flush()
    known = {s.id for s in out}
    for s in out:
        s.ids_mentioned = sorted({i for i in re.findall(r"\b[A-Z]{1,6}-[A-Z0-9]+\b", s.text) if i in known} - {s.id})
    return out


def doc_hash(text: str | None = None) -> str:
    text = text if text is not None else DOC.read_text(encoding="utf-8")
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true", help="fail if the document is out of date")
    a = ap.parse_args()
    text = DOC.read_text(encoding="utf-8")
    new = render(text)
    problems = prose_numbers_match(new)
    if a.check:
        if new != text:
            problems.insert(0, "the generated tables are out of date: run python -m returnguard.policy.document")
        for p in problems:
            print(p)
        sys.exit(1 if problems else 0)
    DOC.write_text(new, encoding="utf-8")
    print(f"wrote {DOC} ({len(sections(new))} sections)" + ("" if not problems else f"; check: {problems}"))


if __name__ == "__main__":
    main()
