"""Policy assistant: retrieval-augmented answers over the policy document (docs/policy.md).

For people: reviewers in the review UI, ops and anyone using the MCP server. It is never part of a
decision. The AI that proposes decisions works from the structured policy facts and the validator
enforces the rules in code; feeding it retrieved prose would make decisions depend on what a search
returned that day.

Retrieval is hybrid, over the document's sections (each with a stable ID such as R-01 or POL-WINDOW):
- keyword: BM25 over the section text, so exact terms ("restocking", "final sale", "R-04") match;
- meaning: cosine similarity of embeddings (the same embedder as the similar-cases search: OpenAI
  live, a word-hashing stand-in offline);
- the two rankings are merged with reciprocal-rank fusion, and a section ID named in the question
  goes first. Sections that don't apply to the asked policy version are left out.

Answering: the model sees only the retrieved sections and must cite their IDs. Code drops citations
to sections it wasn't shown; an answer left with no valid citation is replaced by "not covered", so
the assistant never answers from outside the policy.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass, field

from pydantic import BaseModel, Field

from returnguard.llm.embeddings import get_embedder
from returnguard.policy import document

TOKEN = re.compile(r"[a-z0-9$%]+(?:-[a-z0-9]+)*")
ID_IN_TEXT = re.compile(r"\b[A-Z]{1,6}-[A-Z0-9]+\b")
STOP = {
    "a", "an", "and", "are", "as", "at", "be", "by", "can", "do", "does", "for", "from", "has", "have",
    "how", "i", "if", "in", "is", "it", "its", "may", "of", "on", "or", "the", "to", "was", "what",
    "when", "where", "which", "who", "why", "will", "with", "without", "would", "should", "this", "that",
    "than"
}
RRF_K = 60
NOT_COVERED = "The policy document doesn't cover this. Ask a policy owner before deciding on it."


class PolicyAnswer(BaseModel):
    covered: bool
    answer: str = Field(max_length=1500)
    citations: list[str] = Field(default_factory=list, max_length=8)


def _singular(t: str) -> str:
    """Plural and singular count as the same word ("discounts" matches "discount"). IDs and numbers stay."""
    if len(t) > 3 and t.endswith("s") and not t.endswith("ss") and t.isalpha():
        return t[:-3] + "y" if t.endswith("ies") else t[:-1]
    return t


def tokens(text: str) -> list[str]:
    return [_singular(t) for t in TOKEN.findall(text.lower()) if t not in STOP]


@dataclass
class Hit:
    section: document.Section
    score: float
    keyword: float
    semantic: float | None
    named: bool = False
    via: str | None = None      # shown because this retrieved section refers to it

    def passage(self) -> dict:
        s = self.section
        return {"id": s.id, "title": s.title, "group": s.parent, "text": s.text,
                "applies_from": f"v{s.min_version}", "via": self.via, "score": round(self.score, 4),
                "keyword": round(self.keyword, 3), "semantic": None if self.semantic is None else round(self.semantic, 3)}


@dataclass
class PolicyIndex:
    doc_hash: str
    sections: list[document.Section]
    vectors: list[list[float]] | None = None
    embed_model: str | None = None
    _df: Counter = field(default_factory=Counter)
    _tf: list[Counter] = field(default_factory=list)
    _avgdl: float = 1.0

    def __post_init__(self):
        self._tf = [Counter(tokens(s.search_text)) for s in self.sections]
        for tf in self._tf:
            self._df.update(tf.keys())
        self._avgdl = sum(sum(tf.values()) for tf in self._tf) / max(1, len(self._tf))

    def bm25(self, q: list[str], i: int, k1: float = 1.4, b: float = 0.75) -> float:
        tf, n = self._tf[i], len(self._tf)
        dl = sum(tf.values())
        score = 0.0
        for t in set(q):
            if t not in tf:
                continue
            idf = math.log(1 + (n - self._df[t] + 0.5) / (self._df[t] + 0.5))
            score += idf * tf[t] * (k1 + 1) / (tf[t] + k1 * (1 - b + b * dl / self._avgdl))
        return score

    def search(self, question: str, qvec: list[float] | None, *, version: str | None = None, k: int = 5) -> list[Hit]:
        named = {i for i in ID_IN_TEXT.findall(question)}
        pool = [i for i, s in enumerate(self.sections) if s.applies_to(version)]
        q = tokens(question)
        kw = {i: self.bm25(q, i) for i in pool}
        sem = ({i: sum(a * b for a, b in zip(qvec, self.vectors[i])) for i in pool}
               if qvec is not None and self.vectors else {})
        rank_kw = {i: r for r, i in enumerate(sorted(pool, key=lambda i: -kw[i]))}
        rank_sem = {i: r for r, i in enumerate(sorted(pool, key=lambda i: -sem[i]))} if sem else {}
        hits = []
        for i in pool:
            score = (1 / (RRF_K + rank_kw[i]) if kw[i] > 0 else 0.0) + (1 / (RRF_K + rank_sem[i]) if sem else 0.0)
            is_named = self.sections[i].id in named
            hits.append(Hit(self.sections[i], score + (1.0 if is_named else 0.0), kw[i], sem.get(i), is_named))
        hits.sort(key=lambda h: -h.score)
        return hits[:k]


def with_references(hits: list[Hit], index: PolicyIndex, *, version: str | None, top: int = 3,
                    extra: int = 2) -> list[Hit]:
    """Add the sections the top hits refer to ("... (POL-BALANCE)"), so a rule arrives with the definition
    it depends on. At most `extra` sections, only ones that apply to the version and aren't shown yet."""
    by_id = {s.id: s for s in index.sections}
    shown = {h.section.id for h in hits}
    added: list[Hit] = []
    for h in hits[:top]:
        for ref in h.section.ids_mentioned:
            sec = by_id.get(ref)
            if len(added) >= extra or sec is None or ref in shown or not sec.applies_to(version):
                continue
            shown.add(ref)
            added.append(Hit(sec, 0.0, 0.0, None, via=h.section.id))
    return hits + added


_index: PolicyIndex | None = None


async def get_index() -> tuple[PolicyIndex, float]:
    """The index for the current document, rebuilt when the document changes. Returns (index, embed cost)."""
    global _index
    h = document.doc_hash()
    embedder = get_embedder()
    model = embedder.model if embedder else None
    if _index is not None and _index.doc_hash == h and _index.embed_model == model:
        return _index, 0.0
    secs = document.sections()
    vectors, cost = None, 0.0
    if embedder is not None:
        res = await embedder.embed([s.search_text for s in secs])
        vectors, cost = res.vectors, res.cost_usd
    _index = PolicyIndex(h, secs, vectors, model)
    return _index, cost


async def search(question: str, *, version: str | None = None, k: int = 5) -> tuple[list[Hit], float]:
    idx, cost = await get_index()
    qvec = None
    embedder = get_embedder()
    if embedder is not None and idx.vectors:
        try:
            r = await embedder.embed([question])
            qvec, cost = r.vectors[0], cost + r.cost_usd
        except Exception:  # noqa: BLE001  keyword search still works
            qvec = None
    return idx.search(question, qvec, version=version, k=k), cost


def grounded(ans: PolicyAnswer, shown: list[str]) -> dict:
    """Keep only citations to sections the model was shown. No valid citation: not covered."""
    cites = [c for c in dict.fromkeys(ans.citations) if c in shown]
    dropped = len(set(ans.citations) - set(cites))
    if not ans.covered or not cites:
        return {"covered": False, "answer": NOT_COVERED, "citations": [], "uncited_dropped": dropped,
                "model_said_covered": ans.covered}
    return {"covered": True, "answer": ans.answer, "citations": cites, "uncited_dropped": dropped}


async def ask(question: str, *, version: str | None = None, k: int = 8, router=None) -> dict:
    """Retrieve, answer from the retrieved sections only, check the citations."""
    from returnguard.llm.router import get_router
    from returnguard.policy.loader import load_policy

    version = version or load_policy()["policy_version"]
    hits, cost = await search(question, version=version, k=k)
    if not hits or all(h.keyword == 0 and (h.semantic is None or h.semantic < 0.05) for h in hits):
        return {"question": question, "policy_version": version, "covered": False, "answer": NOT_COVERED,
                "citations": [], "passages": [h.passage() for h in hits], "cost_usd": cost, "model": None}
    idx, _ = await get_index()
    hits = with_references(hits, idx, version=version)
    passages = [h.passage() for h in hits]
    ctx = {"question": question, "policy_version": version,
           "sections": [{"id": p["id"], "title": p["title"], "group": p["group"], "text": p["text"]} for p in passages]}
    res = await (router or get_router()).run("policy_qa", ctx, PolicyAnswer)
    out = grounded(res.obj, [p["id"] for p in passages])
    return {"question": question, "policy_version": version, **out, "passages": passages,
            "cost_usd": round(cost + res.cost_usd, 6), "model": res.model}
