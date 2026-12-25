"""Text embeddings for the similar-past-cases search (reviewer aid only).

- fake mode: FakeEmbedder, deterministic feature hashing over words and word pairs. It measures
  word overlap, not meaning; it exists so the feature runs offline with no keys.
- live mode: OpenAI embeddings (the backup provider, Anthropic, has no embeddings API). Without an
  OpenAI key the feature is off and reviewers see no precedents; nothing else is affected.

Every vector has EMBED_DIMS dimensions to match the `vector(512)` column in db/schema.sql.
Each stored vector records the model that produced it, and search only compares like with like.
"""

from __future__ import annotations

import hashlib
import itertools
import math
import re
import struct
from dataclasses import dataclass
from functools import lru_cache
from typing import Protocol

from returnguard.config import get_settings
from returnguard.llm import cost as costs

EMBED_DIMS = 512
_WORD = re.compile(r"[a-z0-9_$]+")


@dataclass
class EmbedResult:
    vectors: list[list[float]]
    model: str            # stored with each vector, e.g. "text-embedding-3-small@512"
    cost_usd: float


class Embedder(Protocol):
    model: str

    async def embed(self, texts: list[str]) -> EmbedResult: ...


def _normalise(v: list[float]) -> list[float]:
    norm = math.sqrt(sum(x * x for x in v))
    return [x / norm for x in v] if norm else v


class FakeEmbedder:
    model = f"fake-hash@{EMBED_DIMS}"

    async def embed(self, texts: list[str]) -> EmbedResult:
        return EmbedResult([self.vector(t) for t in texts], self.model, 0.0)

    @staticmethod
    def vector(text: str) -> list[float]:
        words = _WORD.findall(text.lower())
        v = [0.0] * EMBED_DIMS
        for feat in words + [f"{a} {b}" for a, b in itertools.pairwise(words)]:
            h = hashlib.blake2b(feat.encode(), digest_size=8).digest()
            v[int.from_bytes(h[:4], "big") % EMBED_DIMS] += 1.0 if h[4] & 1 else -1.0
        return _normalise(v)


class OpenAIEmbedder:
    def __init__(self, api_key: str, model: str, timeout: float):
        from openai import AsyncOpenAI  # lazy, as in llm/providers.py

        from returnguard.observability import wrap_llm_client
        self.client = wrap_llm_client(AsyncOpenAI(api_key=api_key, max_retries=1), "openai")
        self.api_model = model
        self.model = f"{model}@{EMBED_DIMS}"
        self.timeout = timeout

    async def embed(self, texts: list[str]) -> EmbedResult:
        resp = await self.client.embeddings.create(model=self.api_model, input=texts, dimensions=EMBED_DIMS,
                                                   timeout=self.timeout)
        vectors = [_normalise(list(d.embedding)) for d in sorted(resp.data, key=lambda d: d.index)]
        return EmbedResult(vectors, self.model, costs.cost_usd(self.api_model, resp.usage.prompt_tokens, 0))


@lru_cache
def get_embedder() -> Embedder | None:
    """None means the similar-cases feature is off (live mode without an OpenAI key)."""
    s = get_settings()
    if s.llm_mode == "fake":
        return FakeEmbedder()
    if s.openai_api_key:
        return OpenAIEmbedder(s.openai_api_key, s.embedding_model, s.llm_timeout_seconds)
    return None


def to_pgvector(v: list[float]) -> str:
    """Text form accepted by `%s::vector`, so no extra driver package is needed."""
    return "[" + ",".join(f"{x:.6f}" for x in quantize_vector(v)) + "]"


def quantize_vector(v: list[float]) -> list[float]:
    """Match the float32 + 6-decimal representation stored in pgvector."""
    out = []
    for x in v:
        rounded = float(f"{x:.6f}")
        out.append(struct.unpack("<f", struct.pack("<f", rounded))[0])
    return out


def cosine_similarity(a: list[float], b: list[float]) -> float:
    """Cosine similarity over the same quantized vectors used by pgvector."""
    a = quantize_vector(a)
    b = quantize_vector(b)
    dot = sum(x * y for x, y in zip(a, b))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(x * x for x in b))
    return dot / (norm_a * norm_b) if norm_a and norm_b else 0.0
