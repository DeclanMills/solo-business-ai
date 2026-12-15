"""End-to-end integration tests for the Streamlit dashboard's HTTP API client."""

from datetime import datetime, timezone
from pathlib import Path
import py_compile
import sys

import httpx
import pytest

from tests.conftest import make_token

DASHBOARD_DIR = Path(__file__).resolve().parents[2] / "dashboard"
if str(DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(DASHBOARD_DIR))

from api_client import ApiClientError, DashboardApiClient  # noqa: E402


class _TestClientTransport(httpx.BaseTransport):
    """Routes DashboardApiClient calls directly into FastAPI's TestClient."""

    def __init__(self, test_client):
        self._tc = test_client

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        resp = self._tc.request(
            request.method,
            request.url.raw_path.decode("ascii"),
            headers=dict(request.headers),
            content=request.content,
        )
        return httpx.Response(
            status_code=resp.status_code,
            headers=resp.headers,
            content=resp.content,
            request=request,
        )


def test_dashboard_app_compiles_cleanly():
    py_compile.compile(str(DASHBOARD_DIR / "app.py"), doraise=True)
    py_compile.compile(str(DASHBOARD_DIR / "api_client.py"), doraise=True)
    py_compile.compile(str(DASHBOARD_DIR / "command_centre.py"), doraise=True)
    py_compile.compile(str(DASHBOARD_DIR / "storefront_page.py"), doraise=True)


def test_dashboard_dockerfile_copies_every_module():
    dockerfile = (DASHBOARD_DIR / "Dockerfile").read_text()
    for module in DASHBOARD_DIR.glob("*.py"):
        assert module.name in dockerfile, f"dashboard/Dockerfile does not COPY {module.name}"


def test_supabase_sign_in_returns_access_token_and_reports_errors():
    from api_client import supabase_sign_in

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/auth/v1/token"
        assert request.url.params["grant_type"] == "password"
        assert request.headers["apikey"] == "anon-key"
        body = request.read()
        if b"wrong" in body:
            return httpx.Response(400, json={"error_description": "Invalid login credentials"})
        return httpx.Response(200, json={"access_token": "jwt-abc", "token_type": "bearer"})

    transport = httpx.MockTransport(handler)
    session = supabase_sign_in("https://proj.supabase.co", "anon-key", "me@example.com", "pw",
                               transport=transport)
    assert session["access_token"] == "jwt-abc"
    with pytest.raises(ApiClientError, match="Invalid login credentials"):
        supabase_sign_in("https://proj.supabase.co", "anon-key", "me@example.com", "wrong",
                         transport=transport)


def test_dashboard_client_full_owner_workflow(client):
    api = DashboardApiClient(
        base_url="http://testserver",
        token=make_token(),
        transport=_TestClientTransport(client),
    )

    # Health & emergency stop
    assert api.health()["status"] == "ok"
    stop = api.get_emergency_stop()
    assert stop["active"] is True

    # Honest empty portfolio
    overview = api.get_portfolio_overview()
    assert overview["total_businesses"] == 0
    assert api.list_portfolio_agent_runs() == []
    assert api.get_portfolio_ai_usage_rollup()["total_estimated_cost_usd"] == "0.000000"

    # Create business, product, task, and actual finance entry
    biz = api.create_business(
        {
            "name": "Studio One",
            "slug": "studio-one",
            "status": "active",
            "currency": "GBP",
            "monthly_budget_usd": "100.00",
        }
    )
    biz_id = biz["id"]

    prod = api.create_product(
        biz_id, {"name": "Template Pack", "unit_price": "24.00", "currency": "GBP"}
    )
    assert prod["unit_price"] == "24.00"

    task = api.create_task(biz_id, {"title": "Research buyers", "task_type": "research"})
    assert len(api.list_tasks(biz_id)) == 1
    assert api.cancel_task(biz_id, task["id"])["status"] == "cancelled"

    api.record_financial_entry(
        biz_id,
        {
            "entry_type": "revenue",
            "amount": "24.00",
            "currency": "GBP",
            "category": "sales",
            "occurred_at": datetime.now(timezone.utc).isoformat(),
        },
    )
    summary = api.get_finance_summary(biz_id)
    assert summary["revenue_by_currency"] == {"GBP": "24.00"}

    # Request and approve an approval, then confirm emergency stop blocks execution
    appr = api.request_approval(
        biz_id, {"action_type": "publish", "summary": "Publish product listing"}
    )
    api.approve_approval(appr["id"], "Owner approved from dashboard test")
    with pytest.raises(ApiClientError) as exc:
        api.execute_approval(appr["id"])
    assert exc.value.status_code == 409
    assert "emergency stop" in exc.value.detail.lower()

    # Pause, resume, and archive business
    assert api.pause_business(biz_id, "Pausing from dashboard test")["status"] == "paused"
    assert api.resume_business(biz_id, "Resuming from dashboard test")["status"] == "active"
    assert api.update_business(biz_id, {"status": "archived"})["status"] == "archived"
