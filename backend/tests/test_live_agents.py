"""Tests for Milestone 6: live OpenAI Responses adapter, built-in web search cost
tracking, business-type-agnostic role prompts, offline mock mode, and the manual
task-execution endpoint.

Zero live OpenAI API calls are made; OpenAI HTTP responses are mocked via
``httpx.MockTransport``.
"""

from decimal import Decimal
import json
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select

from app.agents.factory import build_model_client, resolve_model_for_provider
from app.agents.mock_client import OfflineMockModelClient
from app.agents.models import ModelConfigurationError, TurnRequest
from app.agents.openai_client import (
    OpenAIResponsesClient,
    calculate_turn_cost_usd,
    extract_proposed_approval,
)
from app.agents.prompts import build_system_prompt, build_user_prompt
from app.agents.runtime import execute_task
from app.auth.owner import Owner
from app.config import Settings
from app.db.models import AIUsageCost, Approval, Business, FinancialEntry, Task
from app.db.scope import business_scope
from app.db.session import create_session_factory
from app.main import create_app
from app.services import emergency_stop
from fastapi.testclient import TestClient

from tests.conftest import JWT_SECRET, OWNER_ID


def _make_settings(db_url: str, **overrides) -> Settings:
    defaults = dict(
        _env_file=None,
        app_env="test",
        database_url=db_url,
        auth_jwt_secret=JWT_SECRET,
        owner_user_id=OWNER_ID,
        agent_execution_enabled=True,
        external_actions_enabled=False,
    )
    defaults.update(overrides)
    return Settings(**defaults)


def test_openai_client_uses_configurable_long_read_timeout():
    settings = Settings(
        _env_file=None,
        app_env="test",
        database_url="sqlite:///./unused.db",
        agent_provider="openai",
        openai_api_key="sk-test-placeholder-not-real",
    )
    client = OpenAIResponsesClient(settings)
    assert client._timeout.read == 240.0
    assert client._timeout.connect == 15.0

    custom = Settings(
        _env_file=None,
        app_env="test",
        database_url="sqlite:///./unused.db",
        agent_provider="openai",
        openai_api_key="sk-test-placeholder-not-real",
        openai_timeout_seconds=180,
    )
    assert OpenAIResponsesClient(custom)._timeout.read == 180
    assert OpenAIResponsesClient(custom, timeout=45)._timeout.read == 45


def _seed_business_and_task(
    session,
    *,
    biz_name: str,
    biz_slug: str,
    biz_desc: str,
    task_title: str,
    task_type: str = "research",
    cost_limit_usd: Decimal = Decimal("0.50"),
):
    emergency_stop.clear(
        session, owner_id=str(OWNER_ID), reason="Cleared for Milestone 6 unit test"
    )
    biz = Business(
        name=biz_name,
        slug=biz_slug,
        description=biz_desc,
        status="active",
        currency="GBP",
    )
    session.add(biz)
    session.flush()
    task = Task(
        business_id=biz.id,
        title=task_title,
        task_type=task_type,
        status="queued",
        cost_limit_usd=cost_limit_usd,
        max_turns=3,
    )
    session.add(task)
    session.commit()
    return biz, task


# --- 1. Safe defaults & factory ---------------------------------------------


def test_defaults_keep_offline_mock_and_execution_disabled(migrated_db):
    settings = Settings(_env_file=None, app_env="test", database_url=migrated_db)
    assert settings.agent_provider == "mock"
    assert settings.agent_execution_enabled is False
    assert settings.external_actions_enabled is False
    assert isinstance(build_model_client(settings), OfflineMockModelClient)
    assert resolve_model_for_provider(settings, "research") == "mock-research"


def test_openai_provider_requires_api_key_and_model(migrated_db):
    settings = _make_settings(migrated_db, agent_provider="openai")
    with pytest.raises(ModelConfigurationError, match="OPENAI_API_KEY"):
        build_model_client(settings)

    with pytest.raises(ModelConfigurationError, match="OPENAI_MODEL_RESEARCH"):
        resolve_model_for_provider(settings, "research")


# --- 2. Business-type-agnostic prompts & offline mock mode ------------------


@pytest.mark.parametrize("role", ["research", "product", "portfolio_manager"])
def test_prompts_support_multiple_business_types(role):
    prompt = build_system_prompt(role)
    assert "small online businesses" in prompt.lower()
    if role in ("research", "product"):
        assert "digital products" in prompt.lower()
        assert "micro-saas" in prompt.lower()
    assert "approval_proposal" in prompt

    req = TurnRequest(
        business_id=uuid4(),
        task_id=uuid4(),
        agent_role=role,
        model="mock-test",
        turn_number=1,
        task_title="Design Small Business Job Manager Excel workbook",
        task_description="Target cleaners, gardeners, mobile car detailers, handymen, dog groomers.",
        previous_summary=None,
        business_context={"business_name": "TradeTemplates UK"},
    )
    user_prompt = build_user_prompt(req)
    assert "TradeTemplates UK" in user_prompt
    assert "Job Manager Excel workbook" in user_prompt


def test_offline_mock_executes_without_api_key_and_routes_publish_to_approval(
    migrated_db, db_session
):
    settings = _make_settings(migrated_db, agent_provider="mock")
    biz, task = _seed_business_and_task(
        db_session,
        biz_name="TradeTemplates UK",
        biz_slug="trade-templates-uk",
        biz_desc="Digital products and downloadable Excel templates for sole traders",
        task_title="Publish Small Business Job Manager workbook listing",
        task_type="product",
    )
    run = execute_task(
        db_session,
        settings,
        business_id=biz.id,
        task_id=task.id,
        agent_role="product",
        model_client=build_model_client(settings),
        model_override=resolve_model_for_provider(settings, "product"),
    )
    assert run.status == "awaiting_approval"
    assert run.provider == "mock"
    assert "[OFFLINE MOCK" in (run.output_summary or "")
    assert run.total_estimated_cost_usd == Decimal("0.000000")

    with business_scope(db_session, biz.id) as scoped:
        approvals = list(db_session.execute(scoped.select(Approval)).scalars().all())
        assert len(approvals) == 1
        assert approvals[0].status == "pending"


# --- 3. Live OpenAI Responses adapter & web-search cost tracking ------------


def test_exact_cost_calculation_includes_web_search_calls():
    cost = calculate_turn_cost_usd(
        input_tokens=1_000,
        output_tokens=500,
        web_search_calls=2,
        input_cost_per_1m_usd=Decimal("2.50"),
        output_cost_per_1m_usd=Decimal("10.00"),
        web_search_cost_per_call_usd=Decimal("0.025000"),
    )
    # 1000 * 2.50 / 1M = 0.0025; 500 * 10.00 / 1M = 0.0050; 2 * 0.025 = 0.0500 => 0.057500
    assert cost == Decimal("0.057500")


def test_openai_research_attaches_web_search_and_tracks_cost_in_limits(
    migrated_db, db_session
):
    captured_requests: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured_requests.append(body)
        return httpx.Response(
            200,
            json={
                "id": "resp_test_123",
                "model": body["model"],
                "output": [
                    {"type": "web_search_call", "id": "ws_1", "status": "completed"},
                    {"type": "web_search_call", "id": "ws_2", "status": "completed"},
                    {
                        "type": "message",
                        "content": [
                            {
                                "type": "output_text",
                                "text": "Competitor pricing for sole-trader job tracker spreadsheets ranges £15–£39.",
                            }
                        ],
                    },
                ],
                "usage": {"input_tokens": 2000, "output_tokens": 1000},
            },
        )

    settings = _make_settings(
        migrated_db,
        agent_provider="openai",
        openai_api_key="sk-test-placeholder-not-real",
        openai_model_research="gpt-6-luna",
        openai_web_search_enabled=True,
        openai_web_search_cost_per_call_usd=Decimal("0.030000"),
        openai_input_cost_per_1m_usd=Decimal("2.50"),
        openai_output_cost_per_1m_usd=Decimal("10.00"),
    )
    client = OpenAIResponsesClient(settings, transport=httpx.MockTransport(handler))

    # Set a tight $0.05 limit so 2 web searches ($0.06) + tokens ($0.015) = $0.075 triggers cost halt!
    biz, task = _seed_business_and_task(
        db_session,
        biz_name="TradeTemplates UK",
        biz_slug="trade-templates-ws",
        biz_desc="Downloadable Excel templates for UK sole traders",
        task_title="Research competitor job tracker spreadsheets for cleaners and gardeners",
        task_type="research",
        cost_limit_usd=Decimal("0.05"),
    )
    run = execute_task(
        db_session,
        settings,
        business_id=biz.id,
        task_id=task.id,
        agent_role="research",
        model_client=client,
    )

    # Verify OpenAI web_search_preview tool was sent for research role
    assert len(captured_requests) == 1
    assert captured_requests[0]["tools"] == [{"type": "web_search_preview"}]

    # Verify web search cost pushed total over $0.05 and halted the run
    assert run.status == "failed_cost_limit"
    assert run.total_estimated_cost_usd == Decimal("0.075000")

    # Verify cost recorded strictly in ai_usage_costs and NEVER financial_entries
    with business_scope(db_session, biz.id) as scoped:
        ai_rows = list(db_session.execute(scoped.select(AIUsageCost)).scalars().all())
        fin_rows = list(db_session.execute(scoped.select(FinancialEntry)).scalars().all())
        assert len(ai_rows) == 1
        assert ai_rows[0].estimated_cost_usd == Decimal("0.075000")
        assert fin_rows == []


def test_openai_product_role_omits_web_search_and_extracts_approval_proposal():
    captured_requests: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured_requests.append(body)
        return httpx.Response(
            200,
            json={
                "model": body["model"],
                "output": [
                    {
                        "type": "message",
                        "content": [
                            {
                                "type": "output_text",
                                "text": (
                                    "Drafted Small Business Job Manager listing.\n"
                                    "```approval_proposal\n"
                                    '{"action_type": "publish_listing", "summary": "Publish workbook on storefront", "payload": {"price_gbp": "29.00"}}\n'
                                    "```"
                                ),
                            }
                        ],
                    }
                ],
                "usage": {"input_tokens": 500, "output_tokens": 300},
            },
        )

    settings = Settings(
        _env_file=None,
        app_env="test",
        database_url="sqlite:///./unused.db",
        agent_provider="openai",
        openai_api_key="sk-test-placeholder-not-real",
        openai_model_product="gpt-6.1-sol",
        openai_web_search_enabled=True,
    )
    client = OpenAIResponsesClient(settings, transport=httpx.MockTransport(handler))
    res = client.run_turn(
        TurnRequest(
            business_id=uuid4(),
            task_id=uuid4(),
            agent_role="product",
            model="gpt-6.1-sol",
            turn_number=1,
            task_title="Draft Job Manager listing",
            task_description=None,
            previous_summary=None,
        )
    )
    assert "tools" not in captured_requests[0]
    assert res.proposed_approval is not None
    assert res.proposed_approval.action_type == "publish_listing"
    assert res.proposed_approval.payload == {"price_gbp": "29.00"}


# --- 4. Manual task execution API endpoint ----------------------------------


def test_run_task_endpoint_enforces_safeguards_and_runs_offline_mock(
    migrated_db, owner_headers
):
    # First: default settings (AGENT_EXECUTION_ENABLED=false) blocks execution
    disabled_settings = _make_settings(migrated_db, agent_execution_enabled=False)
    app_disabled = create_app(disabled_settings)
    with TestClient(app_disabled) as tc:
        biz = tc.post(
            "/api/v1/businesses",
            headers=owner_headers,
            json={"name": "MicroSaaS Lab", "slug": "microsaas-lab", "status": "active", "currency": "USD"},
        ).json()
        task = tc.post(
            f"/api/v1/businesses/{biz['id']}/tasks",
            headers=owner_headers,
            json={"title": "Research micro-SaaS ideas", "task_type": "research"},
        ).json()
        blocked = tc.post(
            f"/api/v1/businesses/{biz['id']}/tasks/{task['id']}/run",
            headers=owner_headers,
            json={"agent_role": "research"},
        )
        assert blocked.status_code == 409

    # Second: AGENT_EXECUTION_ENABLED=true, but Emergency Stop still ACTIVE -> blocked
    enabled_settings = _make_settings(migrated_db, agent_execution_enabled=True, agent_provider="mock")
    app_enabled = create_app(enabled_settings)
    with TestClient(app_enabled) as tc:
        blocked_stop = tc.post(
            f"/api/v1/businesses/{biz['id']}/tasks/{task['id']}/run",
            headers=owner_headers,
            json={"agent_role": "research"},
        )
        assert blocked_stop.status_code == 409
        assert "emergency stop" in blocked_stop.json()["detail"].lower()

        # Clear emergency stop explicitly -> manual run succeeds in offline mock mode
        tc.post(
            "/api/v1/system/emergency-stop/clear",
            headers=owner_headers,
            json={"reason": "Owner cleared stop to test manual offline run"},
        )
        ok = tc.post(
            f"/api/v1/businesses/{biz['id']}/tasks/{task['id']}/run",
            headers=owner_headers,
            json={"agent_role": "research"},
        )
        assert ok.status_code == 201
        body = ok.json()
        assert body["status"] == "completed"
        assert body["provider"] == "mock"
        assert "[OFFLINE MOCK" in body["output_summary"]
