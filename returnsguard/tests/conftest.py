import pytest

from returnguard.policy.loader import load_policy


@pytest.fixture
def rules():
    return load_policy()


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
