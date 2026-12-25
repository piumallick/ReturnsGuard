"""Token pricing per model, USD per 1M tokens (input, output).

GPT-6 Luna's price is from OpenAI's model page (Dec 2026). The others are placeholders:
set real values with PRICES_JSON='{"model-id": [input, output], ...}' before trusting
cost metrics.
"""

from __future__ import annotations

import json
import os

DEFAULT_PRICES = {
    "gpt-6-luna": (0.10, 0.50),
    "gpt-6-sol": (2.00, 10.00),          # placeholder
    "claude-haiku-5-5": (1.00, 5.00),    # placeholder
    "claude-sonnet-5-5": (3.00, 15.00),  # placeholder
    "text-embedding-3-small": (0.02, 0.0),  # placeholder: check OpenAI's pricing page
    "fake-small": (0.10, 0.50),
    "fake-frontier": (2.00, 10.00),
}


def prices() -> dict[str, tuple[float, float]]:
    p = dict(DEFAULT_PRICES)
    override = os.getenv("PRICES_JSON")
    if override:
        p.update({k: tuple(v) for k, v in json.loads(override).items()})
    return p


def cost_usd(model: str, input_tokens: int, output_tokens: int) -> float:
    inp, out = prices().get(model, (3.00, 15.00))   # unknown model: assume expensive
    return round((input_tokens * inp + output_tokens * out) / 1_000_000, 6)


def estimate(model: str, prompt_chars: int, max_output_tokens: int = 600) -> float:
    return cost_usd(model, prompt_chars // 4, max_output_tokens)
