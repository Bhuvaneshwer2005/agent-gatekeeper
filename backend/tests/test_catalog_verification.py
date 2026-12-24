# Regression tests for a purchase whose details don't match the catalog.
#
# The mandate check is only as good as the transaction it is given. A buyer
# agent used to be able to order an 8,999 electronics item while declaring it
# as 1 rupee of footwear, and be approved. These tests go through /decide, so
# they prove the whole pipeline refuses it, not just one function.
#
# The LLM and Razorpay client are both monkeypatched to record any call, so
# this file never makes a real network call.

import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app.audit import audit_log
from app.catalog.catalog_service import get_catalog
from app.main import app
from app.razorpay_client import checkout
from app.registry import mandate_registry
from app.upsell import decision_engine, upsell_engine

client = TestClient(app)


@pytest.fixture
def calls(tmp_path, monkeypatch):
    """Point storage at a temp DB and record every LLM and Razorpay call."""
    recorded = {"llm": 0, "orders": []}
    db_path = tmp_path / "test.db"
    monkeypatch.setattr(audit_log, "DB_PATH", db_path)
    monkeypatch.setattr(mandate_registry, "DB_PATH", db_path)

    def fake_complete_json(system_prompt, user_prompt):
        recorded["llm"] += 1
        return json.dumps({"upsell_sku": None, "justification": "Nothing fits."})

    class FakeOrderResource:
        def create(self, data):
            recorded["orders"].append(data)
            return {"id": "order_test", **data}

    class FakeClient:
        order = FakeOrderResource()

    monkeypatch.setattr(upsell_engine, "complete_json", fake_complete_json)
    monkeypatch.setattr(checkout, "_get_client", lambda: FakeClient())
    return recorded


def mandate_payload(**overrides):
    defaults = {
        "buyer_id": "agent-catalog-1",
        "intent": "Buy running shoes",
        "budget_max": 10000.0,
        "category_allowlist": ["footwear"],
        "expiry": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
    }
    defaults.update(overrides)
    return defaults


def decide(transaction, **mandate_overrides):
    response = client.post(
        "/decide", json={"mandate": mandate_payload(**mandate_overrides), "transaction": transaction}
    )
    assert response.status_code == 200
    return response.json()["validation"]


def assert_refused(validation, rule, calls):
    assert validation["approved"] is False
    assert validation["violated_rule"] == rule
    assert calls == {"llm": 0, "orders": []}


def test_expensive_item_declared_as_cheap_allowed_category_is_refused(calls):
    # The original exploit: WATCH-050 is 8,999 of electronics.
    validation = decide({"sku": "WATCH-050", "category": "footwear", "amount": 1.0}, budget_max=1000.0)
    assert_refused(validation, "catalog_mismatch", calls)


def test_false_category_with_the_real_price_is_refused(calls):
    validation = decide({"sku": "WATCH-050", "category": "footwear", "amount": 8999.0})
    assert_refused(validation, "catalog_mismatch", calls)


@pytest.mark.parametrize("amount", [1.0, 2498.99, 2499.01, 0.001])
def test_any_amount_other_than_the_catalog_price_is_refused(calls, amount):
    validation = decide({"sku": "SHOE-001", "category": "footwear", "amount": amount})
    assert_refused(validation, "catalog_mismatch", calls)


def test_infinite_amount_is_refused_rather_than_crashing(calls):
    body = json.dumps(
        {
            "mandate": mandate_payload(budget_max=float("inf")),
            "transaction": {"sku": "SHOE-001", "category": "footwear", "amount": float("inf")},
        }
    )
    response = client.post("/decide", content=body, headers={"content-type": "application/json"})
    assert response.status_code == 200
    assert_refused(response.json()["validation"], "catalog_mismatch", calls)


def test_unknown_sku_is_refused(calls):
    validation = decide({"sku": "DOES-NOT-EXIST", "category": "footwear", "amount": 10.0})
    assert_refused(validation, "unknown_sku", calls)


def test_out_of_stock_item_is_refused(calls, monkeypatch):
    sold_out = [p.model_copy(update={"stock": 0}) if p.sku == "SHOE-001" else p for p in get_catalog()]
    monkeypatch.setattr(decision_engine, "get_catalog", lambda: sold_out)
    validation = decide({"sku": "SHOE-001", "category": "footwear", "amount": 2499.0})
    assert_refused(validation, "out_of_stock", calls)


def test_registered_mandate_cannot_be_charged_a_false_price(calls):
    # The mandate_id path checks a cumulative total, so prove the real
    # purchase is what gets compared with the catalog there too.
    mandate = client.post("/mandates", json=mandate_payload()).json()
    response = client.post(
        "/decide",
        json={
            "mandate_id": mandate["mandate_id"],
            "transaction": {"sku": "SHOE-001", "category": "footwear", "amount": 1.0},
        },
    )
    assert_refused(response.json()["validation"], "catalog_mismatch", calls)
    assert client.get("/mandates").json()[0]["budget_spent"] == 0


def test_refused_false_price_is_still_audited(calls):
    decide({"sku": "SHOE-001", "category": "footwear", "amount": 1.0})
    with sqlite3.connect(audit_log.DB_PATH) as connection:
        rows = connection.execute(
            "SELECT transaction_amount, validation_approved, violated_rule, razorpay_status FROM audit_log"
        ).fetchall()
    assert rows == [(1.0, 0, "catalog_mismatch", "skipped")]


@pytest.mark.parametrize("product", get_catalog(), ids=lambda product: product.sku)
def test_every_honest_purchase_is_still_approved(calls, product):
    validation = decide(
        {"sku": product.sku, "category": product.category, "amount": product.price},
        category_allowlist=[product.category],
    )
    assert validation["approved"] is True
    assert calls["orders"][0]["amount"] == round(product.price * 100)
