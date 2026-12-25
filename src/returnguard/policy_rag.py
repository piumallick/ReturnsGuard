"""Policy assistant: retrieval-augmented answers over the policy document (docs/policy.md).

For people: reviewers in the review UI, ops and anyone using the MCP server. It is never part of a
decision. The AI that proposes decisions works from the structured policy facts and the validator
enforces the rules in code; feeding it retrieved prose would make decisions depend on what a search
returned that day.

Retrieval is hybrid, over the document's sections (each with a stable ID such as R-01 or POL-WINDOW):
- keyword: BM25 over the section text, so exact terms ("restocking", "final sale", "R-04") match;
- meaning: cosine similarity of embeddings (the same embedder as the similar-cases search: OpenAI
  live, a word-hashing stand-in offline);
- the section vectors are stored in Postgres (pgvector, table policy_section) and the nearest-section
  query runs there; they are re-embedded only when a section's text or the embedding model changes.
  Without a database they are kept in memory (POLICY_VECTOR_STORE=memory, or automatically);
- the two rankings are merged with reciprocal-rank fusion, and a section ID named in the question
  goes first. Sections that don't apply to the asked policy version are left out.

Answering: the model sees only the retrieved sections and must cite their IDs. Code drops citations
to sections it wasn't shown; an answer left with no valid citation is replaced by "not covered", so
the assistant never answers from outside the policy.
"""

from __future__ import annotations

import hashlib
import logging
import math
import re
from collections import Counter
from dataclasses import dataclass, field

from pydantic import BaseModel, Field

from returnguard.config import get_settings
from returnguard.llm.embeddings import cosine_similarity, get_embedder
from returnguard.policy import document

log = logging.getLogger(__name__)
TOKEN = re.compile(r"[a-z0-9$%]+(?:-[a-z0-9]+)*")
ID_IN_TEXT = re.compile(r"\b[A-Z]{1,6}-[A-Z0-9]+\b")
STOP = {
    "a", "an", "and", "are", "as", "at", "be", "by", "can", "do", "does", "for", "from", "has", "have",
    "how", "i", "if", "in", "is", "it", "its", "may", "of", "on", "or", "the", "to", "was", "what",
    "when", "where", "which", "who", "why", "will", "with", "without", "would", "should", "this", "that",
    "than"
}
RRF_K = 60
# Keyword and meaning-based rankings are fused with weights. The offline hash embedder only matches shared
# words, so it gets a small weight (a tie-breaker); a real embedder understands meaning and gets a larger one.
SEMANTIC_WEIGHT = {"fake": 0.1, "live": 1.0}   # live: best of 0.25-4.0 on the eval set (plateau 0.75-1.5)
TITLE_BOOST = 0      # extra weight for title words in keyword scoring (tried 1-2: no gain on the eval set)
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


# Everyday words a customer or reviewer uses, mapped to the policy's own terms. Only the question is expanded.
SYNONYMS = {
    "like new": ["unconfirmed", "confirm"], "never came": ["lost", "transit"], "never arrived": ["lost", "transit"],
    "reviewer take": ["sla", "hour"], "send back": ["return"], "money back": ["refund"],
    "broken": ["damage", "defect"], "cheat": ["abuse", "manipulation"],
}


def expand(question: str) -> str:
    q = question.lower()
    return question + " " + " ".join(w for k, ws in SYNONYMS.items() if k in q for w in ws)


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
    pg: bool = False              # vectors live in Postgres (policy_section); search runs there
    _df: Counter = field(default_factory=Counter)
    _tf: list[Counter] = field(default_factory=list)
    _avgdl: float = 1.0

    def __post_init__(self):
        self._tf = []
        for s in self.sections:
            tf = Counter(tokens(s.search_text))
            for t in tokens(f"{s.id} {s.title}"):
                tf[t] += TITLE_BOOST
            self._tf.append(tf)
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

    def search(self, question: str, qvec: list[float] | None, *, version: str | None = None, k: int = 5,
               sem_scores: dict[str, float] | None = None) -> list[Hit]:
        """`sem_scores` (section ID -> cosine) comes from pgvector; without it, cosine runs on the in-memory vectors."""
        named = {i for i in ID_IN_TEXT.findall(question)}
        pool = [i for i, s in enumerate(self.sections) if s.applies_to(version)]
        q = tokens(expand(question))
        kw = {i: self.bm25(q, i) for i in pool}
        if sem_scores is not None:
            # pgvector returns the nearest sections only; the others rank below them with no semantic score.
            sem = {i: sem_scores.get(self.sections[i].id, -1.0) for i in pool}
        else:
            sem = ({i: cosine_similarity(qvec, self.vectors[i]) for i in pool}
                   if qvec is not None and self.vectors else {})
        rank_kw = {i: r for r, i in enumerate(sorted(pool, key=lambda i: -kw[i]))}
        rank_sem = {i: r for r, i in enumerate(sorted(pool, key=lambda i: -sem[i]))} if sem else {}
        ws = SEMANTIC_WEIGHT["fake" if (self.embed_model or "").startswith("fake") else "live"]
        hits = []
        for i in pool:
            score = (1 / (RRF_K + rank_kw[i]) if kw[i] > 0 else 0.0) + (ws / (RRF_K + rank_sem[i]) if sem and sem[i] > -1.0 else 0.0)
            is_named = self.sections[i].id in named
            has_sem = sem.get(i, -1.0) > -1.0
            hits.append(Hit(self.sections[i], score + (1.0 if is_named else 0.0), kw[i],
                            sem[i] if has_sem else None, is_named))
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


def _text_hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:16]


async def _sync_pgvector(secs: list[document.Section], embedder) -> float:
    """Make policy_section match the document. Sections whose text and model are unchanged keep their
    stored vector (no embedding call); new or changed ones are embedded; removed ones are deleted."""
    from returnguard import db
    from returnguard.llm.embeddings import to_pgvector
    want = {s.id: _text_hash(s.search_text) for s in secs}
    async with db.conn() as c:
        cur = await c.execute("SELECT section_id, text_hash FROM policy_section WHERE embed_model = %s",
                              (embedder.model,))
        have = {r["section_id"]: r["text_hash"] for r in await cur.fetchall()}
    todo = [s for s in secs if have.get(s.id) != want[s.id]]
    cost = 0.0
    res = await embedder.embed([s.search_text for s in todo]) if todo else None
    async with db.conn() as c, c.transaction():
        if res is not None:
            cost = res.cost_usd
            for s, vec in zip(todo, res.vectors):
                await c.execute(
                    "INSERT INTO policy_section (section_id, title, min_version, text_hash, embedding, embed_model) "
                    "VALUES (%s, %s, %s, %s, %s::vector, %s) ON CONFLICT (section_id) DO UPDATE SET "
                    "title = EXCLUDED.title, min_version = EXCLUDED.min_version, text_hash = EXCLUDED.text_hash, "
                    "embedding = EXCLUDED.embedding, embed_model = EXCLUDED.embed_model, updated_at = now()",
                    (s.id, s.title, s.min_version, want[s.id], to_pgvector(vec), res.model))
        await c.execute("DELETE FROM policy_section WHERE NOT (section_id = ANY(%s)) OR embed_model <> %s",
                        (list(want), embedder.model))
    return cost


NEAREST_SQL = """
SELECT section_id, 1 - (embedding <=> %(q)s::vector) AS similarity
  FROM policy_section
 WHERE embed_model = %(model)s AND min_version <= %(vkey)s
 ORDER BY embedding <=> %(q)s::vector
 LIMIT %(n)s
"""


async def _nearest(qvec: list[float], model: str, version: str | None, n: int = 500, c=None) -> dict[str, float]:
    """Cosine similarity of every section for the version, nearest first. A plain HNSW index scan returns only
    hnsw.ef_search (40) candidates whatever the LIMIT, which would leave most of this ~120-section document with no
    semantic score and rank it differently from the in-memory search; Postgres may pick the index on a fresh database.
    iterative_scan = strict_order keeps scanning, in exact order, until LIMIT rows are found. `c` is a connection,
    for tests."""
    from returnguard import db
    from returnguard.llm.embeddings import to_pgvector
    vkey = document._vkey(version) if version else 1e9
    args = {"q": to_pgvector(qvec), "model": model, "vkey": vkey, "n": n}

    async def run(cx):
        async with cx.transaction():
            await cx.execute("SET LOCAL hnsw.iterative_scan = strict_order")
            cur = await cx.execute(NEAREST_SQL, args)
            return {r["section_id"]: float(r["similarity"]) for r in await cur.fetchall()}

    if c is not None:
        return await run(c)
    async with db.conn() as cx:
        return await run(cx)


async def get_index() -> tuple[PolicyIndex, float]:
    """The index for the current document, rebuilt when the document changes. Returns (index, embed cost).
    Vectors go to Postgres (pgvector) when POLICY_VECTOR_STORE=pgvector and the database answers; otherwise
    they stay in memory and search still works."""
    global _index
    h = document.doc_hash()
    embedder = get_embedder()
    model = embedder.model if embedder else None
    if _index is not None and _index.doc_hash == h and _index.embed_model == model:
        return _index, 0.0
    secs = document.sections()
    vectors, cost, pg = None, 0.0, False
    if embedder is not None:
        if get_settings().policy_vector_store == "pgvector":
            try:
                cost, pg = await _sync_pgvector(secs, embedder), True
            except Exception as exc:  # noqa: BLE001  no database or no pgvector: keep vectors in memory
                log.warning("policy vectors: pgvector unavailable (%s); using memory", str(exc)[:120])
        if not pg:
            res = await embedder.embed([s.search_text for s in secs])
            vectors, cost = res.vectors, res.cost_usd
    _index = PolicyIndex(h, secs, vectors, model, pg=pg)
    return _index, cost


async def search(question: str, *, version: str | None = None, k: int = 5) -> tuple[list[Hit], float]:
    idx, cost = await get_index()
    qvec, sem = None, None
    embedder = get_embedder()
    if embedder is not None and (idx.vectors or idx.pg):
        try:
            r = await embedder.embed([question])
            qvec, cost = r.vectors[0], cost + r.cost_usd
            if idx.pg:
                sem = await _nearest(qvec, embedder.model, version)
        except Exception:  # noqa: BLE001  keyword search still works
            qvec, sem = None, None
    return idx.search(question, qvec, version=version, k=k, sem_scores=sem), cost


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
