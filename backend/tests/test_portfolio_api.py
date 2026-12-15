"""Explicitly authorised owner-level portfolio overview tests."""

from datetime import datetime, timezone
from decimal import Decimal
import uuid

from fastapi.testclient import TestClient

from app.db.models import AIUsageCost, Approval, FinancialEntry, Product, Task
from app.main import create_app
from tests.conftest import OTHER_USER_ID, auth_header, make_token


def test_portfolio_overview_fails_closed_when_auth_unconfigured(make_settings, migrated_db):
    app = create_app(make_settings(auth_jwt_secret=None, owner_user_id=None))
    with TestClient(app) as client:
        assert client.get("/api/v1/portfolio/overview").status_code == 503
    app.state.engine.dispose()


def test_portfolio_overview_requires_owner(client):
    assert client.get("/api/v1/portfolio/overview").status_code == 401
    non_owner = auth_header(make_token(sub=OTHER_USER_ID))
    assert client.get("/api/v1/portfolio/overview", headers=non_owner).status_code == 403


def test_empty_portfolio_returns_clean_empty_state(client, owner_headers):
    res = client.get("/api/v1/portfolio/overview", headers=owner_headers)
    assert res.status_code == 200
    body = res.json()
    assert body["total_businesses"] == 0
    assert body["businesses"] == []
    assert body["businesses_by_status"] == {"draft": 0, "active": 0, "paused": 0, "archived": 0}
    assert body["portfolio_actual_financials"] == {
        "revenue_by_currency": {},
        "expense_by_currency": {},
        "net_by_currency": {},
    }
    assert body["portfolio_estimated_ai_usage_cost_usd"] == "0.000000"
    assert body["emergency_stop_active"] is True
    assert body["agent_execution_enabled"] is False
    assert body["external_actions_enabled"] is False


def test_portfolio_overview_aggregates_across_businesses_with_strict_financial_separation(
    client, owner_headers, db_session
):
    biz_a_id = uuid.UUID(
        client.post(
            "/api/v1/businesses",
            headers=owner_headers,
            json={"name": "Shop UK", "slug": "shop-uk", "status": "active", "currency": "GBP"},
        ).json()["id"]
    )
    biz_b_id = uuid.UUID(
        client.post(
            "/api/v1/businesses",
            headers=owner_headers,
            json={"name": "SaaS US", "slug": "saas-us", "status": "archived", "currency": "USD"},
        ).json()["id"]
    )

    now = datetime.now(timezone.utc)
    prod_a = Product(business_id=biz_a_id, name="Guide", currency="GBP", unit_price=Decimal("19.99"))
    db_session.add(prod_a)
    db_session.flush()

    db_session.add_all(
        [
            Task(business_id=biz_a_id, product_id=prod_a.id, title="Open", task_type="research", status="queued"),
            Task(business_id=biz_a_id, title="Done", task_type="research", status="completed"),
            Approval(
                business_id=biz_a_id,
                action_type="publish",
                summary="Needs review",
                payload={},
                status="pending",
                requested_by="agent:research",
            ),
            Approval(
                business_id=biz_a_id,
                action_type="publish",
                summary="Already decided",
                payload={},
                status="approved",
                requested_by="agent:research",
            ),
            # Actual revenue & expenses (GBP for Shop UK, USD for SaaS US)
            FinancialEntry(
                business_id=biz_a_id,
                product_id=prod_a.id,
                entry_type="revenue",
                amount=Decimal("0.10"),
                currency="GBP",
                category="sales",
                occurred_at=now,
            ),
            FinancialEntry(
                business_id=biz_a_id,
                entry_type="revenue",
                amount=Decimal("0.20"),
                currency="GBP",
                category="sales",
                occurred_at=now,
            ),
            FinancialEntry(
                business_id=biz_a_id,
                entry_type="expense",
                amount=Decimal("0.05"),
                currency="GBP",
                category="fees",
                occurred_at=now,
            ),
            FinancialEntry(
                business_id=biz_b_id,
                entry_type="revenue",
                amount=Decimal("100.00"),
                currency="USD",
                category="subscriptions",
                occurred_at=now,
            ),
            # Estimated AI usage costs — strictly separate from actual expenses!
            AIUsageCost(
                business_id=biz_a_id,
                provider="openai",
                model="m1",
                input_tokens=500,
                output_tokens=200,
                estimated_cost_usd=Decimal("0.001250"),
            ),
            AIUsageCost(
                business_id=biz_b_id,
                provider="openai",
                model="m2",
                input_tokens=1000,
                output_tokens=400,
                estimated_cost_usd=Decimal("0.002500"),
            ),
        ]
    )
    db_session.commit()

    res = client.get("/api/v1/portfolio/overview", headers=owner_headers)
    assert res.status_code == 200
    body = res.json()

    assert body["total_businesses"] == 2
    assert body["businesses_by_status"] == {"draft": 0, "active": 1, "paused": 0, "archived": 1}

    by_slug = {b["slug"]: b for b in body["businesses"]}
    uk = by_slug["shop-uk"]
    assert uk["product_count"] == 1
    assert uk["open_task_count"] == 1
    assert uk["pending_approval_count"] == 1
    assert uk["actual_financials"] == {
        "revenue_by_currency": {"GBP": "0.30"},
        "expense_by_currency": {"GBP": "0.05"},
        "net_by_currency": {"GBP": "0.25"},
    }
    assert uk["estimated_ai_usage_cost_usd"] == "0.001250"

    us = by_slug["saas-us"]
    assert us["actual_financials"] == {
        "revenue_by_currency": {"USD": "100.00"},
        "expense_by_currency": {"USD": "0.00"},
        "net_by_currency": {"USD": "100.00"},
    }
    assert us["estimated_ai_usage_cost_usd"] == "0.002500"

    # Portfolio totals keep currencies separate and NEVER mix AI usage costs into actual expenses
    assert body["portfolio_actual_financials"] == {
        "revenue_by_currency": {"GBP": "0.30", "USD": "100.00"},
        "expense_by_currency": {"GBP": "0.05", "USD": "0.00"},
        "net_by_currency": {"GBP": "0.25", "USD": "100.00"},
    }
    assert body["portfolio_estimated_ai_usage_cost_usd"] == "0.003750"
