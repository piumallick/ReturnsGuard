import pytest

from returnguard.policy.loader import load_policy


@pytest.fixture(autouse=True)
def _policy_vectors_in_memory(monkeypatch):
    # Tests must not write into whatever database DATABASE_URL points at; the pgvector test opts in.
    from returnguard.config import get_settings
    monkeypatch.setenv("POLICY_VECTOR_STORE", "memory")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def rules():
    # The older tests assert v3 behaviour; the v4.1 rules have their own tests (test_policy_v4.py).
    return load_policy("v3")


@pytest.fixture
def order():
    return {"order_id": "O1", "delivered_at": "2026-05-01T12:00:00Z", "carrier_proof_of_delivery": True,
            "captured_amount": 150.0, "refunded_to_date": 0.0,
            "lines": [{"line_id": "O1-L1", "sku": "APP-0001", "category": "apparel", "qty": 1, "line_total": 60.0,
                       "final_sale": False},
                      {"line_id": "O1-L2", "sku": "ELE-0002", "category": "electronics", "qty": 1,
                       "line_total": 90.0, "final_sale": False}]}


@pytest.fixture
def charge():
    return {"captured_amount": 150.0, "refunded_total": 0.0}
