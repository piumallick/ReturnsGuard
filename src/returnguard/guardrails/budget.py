"""Per-case AI cost cap. Once reached, no more LLM calls: the case goes to a human."""

from __future__ import annotations


class BudgetExceeded(Exception):
    pass


def check(spent_usd: float, cap_usd: float, next_call_estimate_usd: float = 0.0) -> None:
    if spent_usd + next_call_estimate_usd > cap_usd:
        raise BudgetExceeded(f"case cost ${spent_usd:.4f} + ${next_call_estimate_usd:.4f} exceeds cap ${cap_usd:.4f}")
