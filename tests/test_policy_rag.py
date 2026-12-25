"""The policy document and the policy assistant (RAG): no drift from the policy files, every rule the
code enforces is documented, retrieval finds the right section, answers stay grounded."""

import asyncio
import dataclasses
import re
from pathlib import Path

from returnguard import policy_rag as rag
from returnguard.config import get_settings
from returnguard.llm.router import LLMRouter
from returnguard.policy import document

SRC = Path(__file__).resolve().parents[1] / "src" / "returnguard"


def test_document_matches_the_policy_files():
    text = document.DOC.read_text(encoding="utf-8")
    assert document.render(text) == text, "run: python -m returnguard.policy.document"
    assert document.prose_numbers_match(text) == []


def test_drift_in_the_prose_is_caught():
    text = document.DOC.read_text(encoding="utf-8").replace("above $250", "above $300")
    assert any("$250" in p for p in document.prose_numbers_match(text))


def test_every_rule_the_code_enforces_has_a_section():
    ids = {s.id for s in document.sections()}
    code = "".join((SRC / f).read_text() for f in ("guardrails/validator.py", "policy/tiers.py"))
    cited = set(re.findall(r"\b(R-0\d|EV-01|CM-0\d)\b", code))
    assert cited and cited <= ids, sorted(cited - ids)


def test_sections_have_unique_ids_and_version_limits():
    secs = document.sections()
    ids = [s.id for s in secs]
    assert len(ids) == len(set(ids)) and len(secs) > 40
    by = {s.id: s for s in secs}
    assert by["POL-PARTIAL"].min_version == 2 and by["POL-UNCONFIRMED"].min_version == 3
    assert not by["POL-UNCONFIRMED"].applies_to("v2") and by["POL-UNCONFIRMED"].applies_to("v3")
    assert "Applies:" not in by["POL-PARTIAL"].text
    assert by["R-03"].parent.startswith("The validator")


def test_v4_sections_are_hidden_from_older_versions_and_every_cross_reference_resolves():
    secs = document.sections()
    ids = {s.id for s in secs}
    v4 = [s for s in secs if s.min_version == 4]
    assert {"POL-UNCONFIRMED-V4", "ALWAYS-HUMAN", "PAY-CB-01", "POL-ALLOC-01", "EXEC-RECHECK"} <= {s.id for s in v4}
    assert all(not s.applies_to("v3") and s.applies_to("v4.1") for s in v4)
    text = document.DOC.read_text(encoding="utf-8")
    named = set(re.findall(r"\b[A-Z][A-Z0-9]*(?:-[A-Z0-9]+)+\b", text))
    # STAT-* are statutory parameter names (a table in STAT-PARAMS); ELE-0008 is an example SKU
    assert {i for i in named if not i.startswith("STAT-") and not re.search(r"-\d{4}$", i)} <= ids


def _keyword_index():
    secs = document.sections()
    return rag.PolicyIndex(document.doc_hash(), secs)


def test_keyword_search_finds_the_rule_and_named_ids_come_first():
    idx = _keyword_index()
    assert idx.search("are damaged items ever restocked?", None)[0].section.id == "R-04"
    top = idx.search("what does R-07 say?", None)
    assert top[0].section.id == "R-07" and top[0].named
    assert "POL-UNCONFIRMED" not in [h.section.id for h in idx.search("unconfirmed damage partial refund",
                                                                       None, version="v2", k=20)]


def test_answers_without_a_valid_citation_become_not_covered():
    ok = rag.grounded(rag.PolicyAnswer(covered=True, answer="15 days (POL-WINDOW).", citations=["POL-WINDOW", "X-9"]),
                      ["POL-WINDOW", "R-01"])
    assert ok["covered"] and ok["citations"] == ["POL-WINDOW"] and ok["uncited_dropped"] == 1
    bad = rag.grounded(rag.PolicyAnswer(covered=True, answer="Made up.", citations=["R-99"]), ["R-01"])
    assert not bad["covered"] and bad["answer"] == rag.NOT_COVERED
    said_no = rag.grounded(rag.PolicyAnswer(covered=False, answer="Not in the sections.", citations=["R-01"]),
                           ["R-01"])
    assert not said_no["covered"]


def test_ask_end_to_end_offline(monkeypatch):
    fake = dataclasses.replace(get_settings(), llm_mode="fake")
    monkeypatch.setattr(rag, "get_embedder", lambda: __import__(
        "returnguard.llm.embeddings", fromlist=["FakeEmbedder"]).FakeEmbedder())
    rag._index = None
    res = asyncio.run(rag.ask("Can a final-sale item be refunded if it arrived damaged?", version="v3",
                              router=LLMRouter(fake)))
    assert res["policy_version"] == "v3" and 8 <= len(res["passages"]) <= 10
    assert res["covered"] and set(res["citations"]) <= {p["id"] for p in res["passages"]}
    rag._index = None


def test_mcp_allows_only_the_policy_reads_and_the_ask():
    from returnguard.mcp_server import ReadOnlyApi
    api = ReadOnlyApi("http://x", "r", "o")
    assert api._allowed("GET", "/policy/search") and api._allowed("POST", "/policy/ask")
    assert not api._allowed("POST", "/policy/search") and not api._allowed("GET", "/policy/reindex")


def test_every_policy_category_has_a_section_that_states_its_numbers():
    text = document.DOC.read_text(encoding="utf-8")
    assert document.category_prose_match(text) == []
    drifted = text.replace("The return window is 15 days", "The return window is 20 days")
    assert any("CAT-ELECTRONICS" in p for p in document.category_prose_match(drifted))


def test_the_catalogue_uses_only_policy_categories_and_their_sku_prefixes():
    import csv

    from returnguard.policy.loader import load_policy, policy_versions
    products = list(csv.DictReader((SRC.parents[1] / "data" / "products.csv").open()))
    cats = {p["category"] for p in products}
    for v in policy_versions():
        assert cats <= set(load_policy(v)["return_window_days"]), v
    assert all(p["sku"].startswith(document.sku_prefix(p["category"]) + "-") for p in products)


def test_a_product_name_finds_its_category_section():
    idx = _keyword_index()
    top = [h.section.id for h in idx.search("how long to send back headphones?", None, k=3)]
    assert "CAT-ELECTRONICS" in top
    assert idx.search("can opened make-up be returned?", None, k=3)[0].section.id == "CAT-BEAUTY"


def test_a_rule_arrives_with_the_sections_it_refers_to():
    idx = _keyword_index()
    hits = idx.search("Can we ever refund more than the customer paid?", None, k=8)
    assert hits[0].section.id == "R-01"
    out = rag.with_references(hits, idx, version="v3")
    ids = [h.section.id for h in out]
    assert "POL-BALANCE" in ids and len(ids) == len(set(ids)) <= len(hits) + 2
    assert next(h for h in out if h.section.id == "POL-BALANCE").via in {h.section.id for h in hits[:3]} \
        or "POL-BALANCE" in [h.section.id for h in hits]
    v2 = rag.with_references(idx.search("unconfirmed damage partial refund", None, version="v2", k=8), idx, version="v2")
    assert "POL-UNCONFIRMED" not in [h.section.id for h in v2]


def test_plural_and_singular_match():
    assert rag.tokens("discounts and vouchers, deliveries") == rag.tokens("discount and voucher, delivery")
    assert rag.tokens("R-01 glass $250 days") == ["r-01", "glass", "$250", "day"]   # IDs, numbers, -ss kept
