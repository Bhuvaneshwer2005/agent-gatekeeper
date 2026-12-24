# Regression tests for simultaneous purchases against one mandate.
#
# /decide used to read what a mandate had spent, call the LLM and Razorpay,
# and only then record the new spend. Every request that arrived in between
# saw the old balance, so a 1,000 mandate could approve several purchases of
# 599 at once.
#
# A barrier makes every request read the balance before any of them can
# spend, so the race happens on every run instead of depending on timing.
# The LLM and Razorpay client are both monkeypatched - no network calls.

import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app import main
from app.audit import audit_log
from app.razorpay_client import checkout
from app.registry import mandate_registry
from app.upsell import upsell_engine

client = TestClient(main.app)

REQUESTS = 4
PRICE = 599.0  # INSOLE-020


@pytest.fixture
def calls(tmp_path, monkeypatch):
    """Point storage at a temp DB and record every LLM and Razorpay call."""
    recorded = {"llm": [], "orders": []}
    db_path = tmp_path / "test.db"
    monkeypatch.setattr(audit_log, "DB_PATH", db_path)
    monkeypatch.setattr(mandate_registry, "DB_PATH", db_path)

    def spent_so_far():
        return sum(m["budget_spent"] for m in mandate_registry.list_mandates())

    def fake_complete_json(system_prompt, user_prompt):
        recorded["llm"].append(spent_so_far())
        return json.dumps({"upsell_sku": None, "justification": "Nothing fits."})

    class FakeOrderResource:
        def create(self, data):
            recorded["orders"].append(spent_so_far())
            return {"id": "order_test", **data}

    class FakeClient:
        order = FakeOrderResource()

    monkeypatch.setattr(upsell_engine, "complete_json", fake_complete_json)
    monkeypatch.setattr(checkout, "_get_client", lambda: FakeClient())
    return recorded


def issue_mandate(budget_max):
    response = client.post(
        "/mandates",
        json={
            "buyer_id": "agent-race-1",
            "intent": "Buy running gear",
            "budget_max": budget_max,
            "category_allowlist": ["footwear"],
            "expiry": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
        },
    )
    return response.json()["mandate_id"]


def purchase(mandate_id):
    response = client.post(
        "/decide",
        json={
            "mandate_id": mandate_id,
            "transaction": {"sku": "INSOLE-020", "category": "footwear", "amount": PRICE},
        },
    )
    assert response.status_code == 200
    return response.json()["validation"]


# 1,000 covers one purchase of 599; 1,500 covers two.
@pytest.mark.parametrize("budget_max, affordable", [(1000.0, 1), (1500.0, 2)])
def test_simultaneous_purchases_cannot_overspend_a_mandate(calls, monkeypatch, budget_max, affordable):
    mandate_id = issue_mandate(budget_max)
    all_have_read = threading.Barrier(REQUESTS, timeout=10)

    def read_then_wait(requested_id):
        record = mandate_registry.get_mandate(requested_id)
        all_have_read.wait()
        return record

    monkeypatch.setattr(main, "get_mandate", read_then_wait)

    with ThreadPoolExecutor(REQUESTS) as pool:
        results = list(pool.map(purchase, [mandate_id] * REQUESTS))

    approved = [r for r in results if r["approved"]]
    refused = [r for r in results if not r["approved"]]
    assert len(approved) == affordable
    assert mandate_registry.get_mandate(mandate_id)["budget_spent"] == affordable * PRICE

    assert all(r["violated_rule"] == "budget_exceeded" for r in refused)
    assert all("another purchase" in r["detail"].lower() for r in refused)

    # A refused purchase must never reach the LLM or Razorpay.
    assert len(calls["llm"]) <= affordable
    assert len(calls["orders"]) == affordable

    with sqlite3.connect(audit_log.DB_PATH) as connection:
        rows = connection.execute(
            "SELECT razorpay_status, COUNT(*) FROM audit_log GROUP BY razorpay_status"
        ).fetchall()
    assert dict(rows) == {"created": affordable, "skipped": REQUESTS - affordable}


def test_budget_is_already_reserved_when_the_llm_and_razorpay_are_called(calls):
    # 1,500 leaves room for an upsell, so the LLM genuinely runs here.
    assert purchase(issue_mandate(1500.0))["approved"] is True
    assert calls == {"llm": [PRICE], "orders": [PRICE]}
