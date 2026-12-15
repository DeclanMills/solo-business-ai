"""Milestone 3 tests: actual finance ledger, estimated AI usage rollups, empty states, and middleware."""

from datetime import datetime, timezone

from fastapi.testclient import TestClient

from app.main import create_app


def _create_biz(client, headers, slug: str) -> str:
    return client.post(
        "/api/v1/businesses",
        headers=headers,
        json={"name": f"Biz {slug}", "slug": slug, "status": "active", "currency": "GBP"},
    ).json()["id"]


def test_honest_empty_state_responses_across_all_endpoints(client, owner_headers):
    biz_id = _create_biz(client, owner_headers, "empty-state")

    assert client.get(f"/api/v1/businesses/{biz_id}/products", headers=owner_headers).json() == []
    assert client.get(f"/api/v1/businesses/{biz_id}/tasks", headers=owner_headers).json() == []
    assert client.get("/api/v1/approvals", headers=owner_headers).json() == []
    assert (
        client.get(f"/api/v1/businesses/{biz_id}/finance/entries", headers=owner_headers).json()
        == []
    )
    assert client.get(
        f"/api/v1/businesses/{biz_id}/finance/summary", headers=owner_headers
    ).json() == {
        "business_id": biz_id,
        "entry_count": 0,
        "revenue_by_currency": {},
        "expense_by_currency": {},
        "net_by_currency": {},
    }
    assert client.get(
        f"/api/v1/businesses/{biz_id}/ai-usage/rollup", headers=owner_headers
    ).json() == {
        "business_id": biz_id,
        "record_count": 0,
        "total_input_tokens": 0,
        "total_output_tokens": 0,
        "total_estimated_cost_usd": "0.000000",
        "by_model": [],
    }
    assert client.get("/api/v1/portfolio/ai-usage/rollup", headers=owner_headers).json() == {
        "business_id": None,
        "record_count": 0,
        "total_input_tokens": 0,
        "total_output_tokens": 0,
        "total_estimated_cost_usd": "0.000000",
        "by_model": [],
    }


def test_actual_finance_ledger_and_estimated_ai_usage_rollups_stay_strictly_separate(
    client, owner_headers
):
    biz_a = _create_biz(client, owner_headers, "fin-a")
    biz_b = _create_biz(client, owner_headers, "fin-b")
    now = datetime.now(timezone.utc).isoformat()

    # Record actual revenue and expenses (exact decimal arithmetic: 0.10 + 0.20 = 0.30)
    for payload in (
        {"entry_type": "revenue", "amount": "0.10", "currency": "GBP", "category": "sales", "occurred_at": now},
        {"entry_type": "revenue", "amount": "0.20", "currency": "GBP", "category": "sales", "occurred_at": now},
        {"entry_type": "expense", "amount": "0.05", "currency": "GBP", "category": "fees", "occurred_at": now},
        {"entry_type": "revenue", "amount": "50.00", "currency": "USD", "category": "sales", "occurred_at": now},
    ):
        res = client.post(
            f"/api/v1/businesses/{biz_a}/finance/entries", headers=owner_headers, json=payload
        )
        assert res.status_code == 201

    # Reject invalid amounts (zero, negative, >2 decimals)
    for bad in ("0.00", "-5.00", "1.234"):
        assert (
            client.post(
                f"/api/v1/businesses/{biz_a}/finance/entries",
                headers=owner_headers,
                json={
                    "entry_type": "revenue",
                    "amount": bad,
                    "currency": "GBP",
                    "category": "sales",
                    "occurred_at": now,
                },
            ).status_code
            == 422
        )

    # Record estimated AI usage costs in both businesses
    assert (
        client.post(
            f"/api/v1/businesses/{biz_a}/ai-usage",
            headers=owner_headers,
            json={
                "provider": "openai",
                "model": "model-a",
                "input_tokens": 200,
                "output_tokens": 100,
                "estimated_cost_usd": "0.001250",
            },
        ).status_code
        == 201
    )
    assert (
        client.post(
            f"/api/v1/businesses/{biz_b}/ai-usage",
            headers=owner_headers,
            json={
                "provider": "openai",
                "model": "model-b",
                "input_tokens": 400,
                "output_tokens": 200,
                "estimated_cost_usd": "0.002500",
            },
        ).status_code
        == 201
    )

    # Actual finance summary NEVER includes estimated AI usage costs
    fin_summary = client.get(
        f"/api/v1/businesses/{biz_a}/finance/summary", headers=owner_headers
    ).json()
    assert fin_summary == {
        "business_id": biz_a,
        "entry_count": 4,
        "revenue_by_currency": {"GBP": "0.30", "USD": "50.00"},
        "expense_by_currency": {"GBP": "0.05", "USD": "0.00"},
        "net_by_currency": {"GBP": "0.25", "USD": "50.00"},
    }

    # Filter finance entries
    gbp_expenses = client.get(
        f"/api/v1/businesses/{biz_a}/finance/entries?entry_type=expense&currency=GBP",
        headers=owner_headers,
    ).json()
    assert len(gbp_expenses) == 1
    assert gbp_expenses[0]["amount"] == "0.05"

    # Per-business AI usage rollup
    ai_a = client.get(
        f"/api/v1/businesses/{biz_a}/ai-usage/rollup", headers=owner_headers
    ).json()
    assert ai_a["total_estimated_cost_usd"] == "0.001250"
    assert ai_a["total_input_tokens"] == 200
    assert len(ai_a["by_model"]) == 1

    # Portfolio AI usage rollup across all businesses
    ai_portfolio = client.get("/api/v1/portfolio/ai-usage/rollup", headers=owner_headers).json()
    assert ai_portfolio["record_count"] == 2
    assert ai_portfolio["total_input_tokens"] == 600
    assert ai_portfolio["total_output_tokens"] == 300
    assert ai_portfolio["total_estimated_cost_usd"] == "0.003750"
    assert [m["model"] for m in ai_portfolio["by_model"]] == ["model-a", "model-b"]


def test_jwt_middleware_protects_new_routes_while_health_stays_public(make_settings, migrated_db):
    app = create_app(make_settings(auth_jwt_secret=None, owner_user_id=None))
    with TestClient(app) as client:
        assert client.get("/api/v1/health").status_code == 200
        assert client.get("/api/v1/approvals").status_code == 503
        assert client.get("/api/v1/portfolio/ai-usage/rollup").status_code == 503
    app.state.engine.dispose()
