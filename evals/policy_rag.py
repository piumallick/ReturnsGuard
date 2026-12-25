"""Eval of the policy assistant (src/returnguard/policy_rag.py) on evals/policy_questions.jsonl.

Each question lists the sections that answer it (`expect`), others that are also relevant (`also`),
or is marked out_of_scope (the policy doesn't cover it). The questions were written by hand for this
document; they are a check that retrieval finds the right section, not a benchmark.

Retrieval (no model calls beyond query embeddings):
- hit@1 / hit@3 / hit@5: an `expect` section is in the top 1 / 3 / 5;
- MRR: mean reciprocal rank of the first `expect` section;
- per mode: keyword only, embeddings only, hybrid (what the assistant uses).
Answers (--answer, one model call per question):
- in-scope answered and citing an `expect` or `also` section;
- out-of-scope questions answered "not covered" instead of an invented rule.

    python -m evals.policy_rag                 # retrieval, offline embedder unless LLM_MODE=live
    python -m evals.policy_rag --answer        # plus answers (live needs OPENAI_API_KEY)
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from returnguard import policy_rag
from returnguard.llm.embeddings import cosine_similarity, get_embedder

QUESTIONS = ROOT / "evals/policy_questions.jsonl"


def load(path: Path = QUESTIONS) -> list[dict]:
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]


def rank_metrics(ranked: list[list[str]], expected: list[list[str]]) -> dict:
    pairs = [(r, e) for r, e in zip(ranked, expected) if e]
    def hit(n):
        return round(sum(any(x in e for x in r[:n]) for r, e in pairs) / len(pairs), 3) if pairs else None
    mrr = [next((1 / (i + 1) for i, x in enumerate(r) if x in e), 0.0) for r, e in pairs]
    return {"questions": len(pairs), "hit@1": hit(1), "hit@3": hit(3), "hit@5": hit(5), "hit@8": hit(8),
            "mrr": round(sum(mrr) / len(mrr), 3) if mrr else None}


def ver(q: dict) -> str:
    """The policy version a question is asked under. The assistant filters sections by the case's version,
    so questions run under v3 (the active version) unless they say otherwise ("version": "v4.1")."""
    return q.get("version", "v3")


async def retrieval(qs: list[dict]) -> dict:
    """Keyword, semantic and hybrid retrieval. Where the vectors live (Postgres or memory) follows
    POLICY_VECTOR_STORE; --store sets it."""
    idx, build_cost = await policy_rag.get_index()
    embedder = get_embedder()
    have_vecs = embedder is not None and (idx.vectors or idx.pg)
    emb = await embedder.embed([q["q"] for q in qs]) if have_vecs else None
    vecs = emb.vectors if emb else [None] * len(qs)
    keyword_only = policy_rag.PolicyIndex(idx.doc_hash, idx.sections, None, None)

    async def near(q, v):        # section IDs by cosine, best first (pgvector or in-memory)
        if idx.pg:
            sc = await policy_rag._nearest(v, idx.embed_model, ver(q), n=8)
            return list(sc)
        pool = (i for i, s in enumerate(idx.sections) if s.applies_to(ver(q)))
        return [idx.sections[i].id for i in sorted(pool, key=lambda i: -cosine_similarity(v, idx.vectors[i]))[:8]]

    async def hybrid(q, v):
        sem = await policy_rag._nearest(v, idx.embed_model, ver(q)) if idx.pg and v else None
        return [h.section.id for h in idx.search(q["q"], v, version=ver(q), k=8, sem_scores=sem)]

    hyb = [await hybrid(q, v) for q, v in zip(qs, vecs)]
    exp = [q["expect"] for q in qs]
    out = {"embedder": idx.embed_model or "none", "vector_store": "pgvector" if idx.pg else "memory", "answer_k": 8,
           "embed_cost_usd": round(build_cost + (emb.cost_usd if emb else 0.0), 6),
           "keyword": rank_metrics([[h.section.id for h in keyword_only.search(q["q"], None, version=ver(q), k=8)] for q in qs], exp),
           "hybrid": rank_metrics(hyb, exp)}
    if have_vecs:
        out["semantic"] = rank_metrics([await near(q, v) for q, v in zip(qs, vecs)], exp)
    out["hybrid_misses_top8"] = [{"q": q["q"], "expect": q["expect"], "top8": top}
                                 for q, top in zip(qs, hyb) if q["expect"] and not any(x in q["expect"] for x in top)]
    out["hybrid_top8"] = hyb
    return out


async def answers(qs: list[dict], concurrency: int = 4) -> dict:
    sem = asyncio.Semaphore(concurrency)

    async def one(q):
        async with sem:
            try:
                return q, await policy_rag.ask(q["q"])
            except Exception as exc:  # noqa: BLE001
                return q, {"error": f"{type(exc).__name__}: {str(exc)[:150]}"}

    res = await asyncio.gather(*[one(q) for q in qs])
    ins = [(q, r) for q, r in res if not q.get("out_of_scope") and "error" not in r]
    outs = [(q, r) for q, r in res if q.get("out_of_scope") and "error" not in r]
    good = [(q, r) for q, r in ins if r["covered"] and set(r["citations"]) & set(q["expect"] + q.get("also", []))]
    return {
        "errors": sum("error" in r for _, r in res),
        "in_scope_answered_with_right_citation": f"{len(good)}/{len(ins)}",
        "in_scope_said_not_covered": [q["q"] for q, r in ins if not r["covered"]],
        "in_scope_wrong_citation": [{"q": q["q"], "cited": r["citations"], "expect": q["expect"]}
                                    for q, r in ins if r["covered"] and (q, r) not in good],
        "out_of_scope_said_not_covered": f"{sum(not r['covered'] for _, r in outs)}/{len(outs)}",
        "out_of_scope_answered": [{"q": q["q"], "answer": r["answer"][:200], "cited": r["citations"]}
                                  for q, r in outs if r["covered"]],
        "uncited_dropped": sum(r.get("uncited_dropped", 0) for _, r in res if "error" not in r),
        "cost_usd": round(sum(r.get("cost_usd", 0) for _, r in res if "error" not in r), 5),
        "samples": [{"q": q["q"], "answer": r["answer"], "cited": r["citations"]} for q, r in ins[:4]],
    }


async def main_async(a) -> None:
    qs = load()
    out = {"retrieval": await retrieval(qs)}
    if a.answer:
        out["answers"] = await answers(qs)
    from returnguard import db
    await db.close_pool()
    print(json.dumps({k: ({x: y for x, y in v.items() if x != 'hybrid_top8'} if k == 'retrieval' else v) for k, v in out.items()}, indent=2))
    if a.out:
        Path(a.out).write_text(json.dumps(out, indent=2) + "\n", encoding="utf-8")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--answer", action="store_true", help="also answer every question (model calls)")
    ap.add_argument("--store", choices=["pgvector", "memory"], help="where section vectors live (default: POLICY_VECTOR_STORE)")
    ap.add_argument("--out", help="write the results as JSON")
    a = ap.parse_args()
    if a.store:
        os.environ["POLICY_VECTOR_STORE"] = a.store
    asyncio.run(main_async(a))


if __name__ == "__main__":
    main()
