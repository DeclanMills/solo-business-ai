"""Milestone 4 tests: bounded agent runtime, safety limits, mid-run halts, and agent-runs API."""

from decimal import Decimal
import uuid

import pytest
from sqlalchemy import select

from app.agents.models import (
    ModelConfigurationError,
    ProposedApproval,
    TurnRequest,
    TurnResult,
    resolve_model_for_role,
)
from app.agents.runtime import TaskNotClaimableError, claim_next_task, execute_task
from app.agents.tracing import NoOpTracer
from app.auth.owner import Owner
from app.db.models import AIUsageCost, Approval, FinancialEntry, Task
from app.services import businesses as business_service
from app.services import emergency_stop
from app.services import operations as ops
from app.services.emergency_stop import CapabilityDisabledError, EmergencyStopActiveError
from tests.conftest import OWNER_ID


class ScriptedModelClient:
    provider = "stub"

    def __init__(self, turns: list[TurnResult | Exception], *, on_turn=None):
        self._turns = list(turns)
        self._on_turn = on_turn
        self.calls: list[TurnRequest] = []

    def run_turn(self, request: TurnRequest) -> TurnResult:
        self.calls.append(request)
        if self._on_turn is not None:
            self._on_turn(request)
        item = self._turns.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def _agent_enabled_settings(make_settings):
    return make_settings(
        agent_execution_enabled=True,
        openai_model_research="configured-research-model",
        openai_model_product="configured-product-model",
        openai_model_portfolio_manager="configured-pm-model",
    )


def _setup_business_and_task(db_session, *, slug: str, **task_overrides):
    owner = Owner(user_id=str(OWNER_ID))
    biz = business_service.create_business(
        db_session, owner=owner, name=f"Biz {slug}", slug=slug, status="active"
    )
    task = ops.create_task(
        db_session,
        business_id=biz.id,
        owner=owner,
        title="Analyze market",
        task_type="research",
        **task_overrides,
    )
    return owner, biz, task


def test_model_name_resolved_from_config_never_hardcoded(make_settings):
    unconfigured = make_settings(agent_execution_enabled=True)
    with pytest.raises(ModelConfigurationError):
        resolve_model_for_role(unconfigured, "research")

    configured = _agent_enabled_settings(make_settings)
    assert resolve_model_for_role(configured, "research") == "configured-research-model"


def test_claim_task_respects_emergency_stop_capability_and_business_pause(
    db_session, make_settings
):
    owner, biz, task = _setup_business_and_task(db_session, slug="claim-guards")
    enabled = _agent_enabled_settings(make_settings)

    # 1. Global emergency stop active -> blocked even when agent_execution_enabled=True
    with pytest.raises(EmergencyStopActiveError):
        claim_next_task(db_session, enabled, owner=owner)

    # 2. Clear stop, but default settings have agent_execution_enabled=False -> blocked
    emergency_stop.clear(db_session, owner_id=owner.user_id, reason="Clear stop for claim test")
    with pytest.raises(CapabilityDisabledError):
        claim_next_task(db_session, make_settings(), owner=owner)

    # 3. Pause the business -> worker skips its queued tasks
    business_service.pause_business(
        db_session, owner=owner, business_id=biz.id, reason="Pause business before claim"
    )
    assert claim_next_task(db_session, enabled, owner=owner) is None

    # 4. Resume the business -> task is claimed cleanly
    business_service.resume_business(
        db_session, owner=owner, business_id=biz.id, reason="Resume business for claim"
    )
    claimed = claim_next_task(db_session, enabled, owner=owner)
    assert claimed is not None
    assert claimed.id == task.id
    assert claimed.status == "claimed"


def test_successful_run_records_ai_usage_and_never_touches_actual_financials(
    db_session, make_settings
):
    owner, biz, task = _setup_business_and_task(db_session, slug="ok-run")
    enabled = _agent_enabled_settings(make_settings)
    emergency_stop.clear(db_session, owner_id=owner.user_id, reason="Clear stop for run test")

    tracer = NoOpTracer()
    client = ScriptedModelClient(
        [
            TurnResult(
                provider="stub",
                model="configured-research-model",
                input_tokens=120,
                output_tokens=60,
                estimated_cost_usd=Decimal("0.001500"),
                output_text="Drafted research brief.",
                done=True,
            )
        ]
    )

    run = execute_task(
        db_session,
        enabled,
        business_id=biz.id,
        task_id=task.id,
        agent_role="research",
        model_client=client,
        tracer=tracer,
    )
    assert run.status == "completed"
    assert run.turns_used == 1
    assert run.total_estimated_cost_usd == Decimal("0.001500")
    assert run.output_summary == "Drafted research brief."
    assert run.trace_id is not None

    # AIUsageCost recorded; actual financial_entries untouched!
    ai_rows = db_session.execute(
        select(AIUsageCost).where(AIUsageCost.business_id == biz.id)
    ).scalars().all()
    assert len(ai_rows) == 1
    assert ai_rows[0].estimated_cost_usd == Decimal("0.001500")
    assert db_session.execute(select(FinancialEntry)).scalars().all() == []


def test_mid_run_emergency_stop_halts_before_next_turn(app, make_settings):
    enabled = _agent_enabled_settings(make_settings)
    owner_session = app.state.session_factory()
    worker_session = app.state.session_factory()
    try:
        owner, biz, task = _setup_business_and_task(owner_session, slug="mid-stop")
        emergency_stop.clear(owner_session, owner_id=owner.user_id, reason="Clear for mid-run test")

        def activate_stop_after_turn_1(req: TurnRequest):
            if req.turn_number == 1:
                emergency_stop.activate(
                    owner_session,
                    owner_id=owner.user_id,
                    reason="Owner activated stop mid-run!",
                )

        model_client = ScriptedModelClient(
            [
                TurnResult(
                    provider="stub",
                    model="configured-research-model",
                    input_tokens=50,
                    output_tokens=20,
                    estimated_cost_usd=Decimal("0.000500"),
                    output_text="Turn 1 done",
                    done=False,
                ),
                TurnResult(
                    provider="stub",
                    model="configured-research-model",
                    input_tokens=50,
                    output_tokens=20,
                    estimated_cost_usd=Decimal("0.000500"),
                    output_text="Should never execute",
                    done=True,
                ),
            ],
            on_turn=activate_stop_after_turn_1,
        )

        run = execute_task(
            worker_session,
            enabled,
            business_id=biz.id,
            task_id=task.id,
            agent_role="research",
            model_client=model_client,
        )
        assert run.status == "halted_emergency_stop"
        assert run.turns_used == 1
        assert len(model_client.calls) == 1
    finally:
        owner_session.close()
        worker_session.close()


def test_mid_run_business_pause_halts_before_next_turn(app, make_settings):
    enabled = _agent_enabled_settings(make_settings)
    owner_session = app.state.session_factory()
    worker_session = app.state.session_factory()
    try:
        owner, biz, task = _setup_business_and_task(owner_session, slug="mid-pause")
        emergency_stop.clear(owner_session, owner_id=owner.user_id, reason="Clear for pause test")

        def pause_after_turn_1(req: TurnRequest):
            if req.turn_number == 1:
                business_service.pause_business(
                    owner_session,
                    owner=owner,
                    business_id=biz.id,
                    reason="Pausing business mid-run",
                )

        model_client = ScriptedModelClient(
            [
                TurnResult(
                    provider="stub",
                    model="configured-research-model",
                    input_tokens=50,
                    output_tokens=20,
                    estimated_cost_usd=Decimal("0.000500"),
                    output_text="Turn 1",
                    done=False,
                ),
            ],
            on_turn=pause_after_turn_1,
        )

        run = execute_task(
            worker_session,
            enabled,
            business_id=biz.id,
            task_id=task.id,
            agent_role="research",
            model_client=model_client,
        )
        assert run.status == "halted_business_paused"
        assert run.turns_used == 1
    finally:
        owner_session.close()
        worker_session.close()


def test_cost_limit_max_turns_and_timeout_limits_enforced(db_session, make_settings):
    enabled = _agent_enabled_settings(make_settings)
    owner, biz_cost, task_cost = _setup_business_and_task(
        db_session, slug="limit-cost", cost_limit_usd=Decimal("0.01")
    )
    emergency_stop.clear(db_session, owner_id=owner.user_id, reason="Clear for limit tests")

    # 1. Cost limit exceeded
    run_cost = execute_task(
        db_session,
        enabled,
        business_id=biz_cost.id,
        task_id=task_cost.id,
        agent_role="research",
        model_client=ScriptedModelClient(
            [
                TurnResult(
                    provider="stub",
                    model="configured-research-model",
                    input_tokens=1000,
                    output_tokens=500,
                    estimated_cost_usd=Decimal("0.020000"),
                    output_text="Expensive turn",
                    done=False,
                )
            ]
        ),
    )
    assert run_cost.status == "failed_cost_limit"

    # 2. Max turns exceeded
    task_turns = ops.create_task(
        db_session,
        business_id=biz_cost.id,
        owner=owner,
        title="Looping task",
        task_type="research",
        max_turns=2,
    )
    run_turns = execute_task(
        db_session,
        enabled,
        business_id=biz_cost.id,
        task_id=task_turns.id,
        agent_role="research",
        model_client=ScriptedModelClient(
            [
                TurnResult("stub", "m", 10, 10, Decimal("0.000100"), "t1", done=False),
                TurnResult("stub", "m", 10, 10, Decimal("0.000100"), "t2", done=False),
            ]
        ),
    )
    assert run_turns.status == "failed_max_turns"
    assert run_turns.turns_used == 2

    # 3. Timeout exceeded (using injectable clock)
    task_timeout = ops.create_task(
        db_session,
        business_id=biz_cost.id,
        owner=owner,
        title="Slow task",
        task_type="research",
        timeout_seconds=10,
    )
    ticks = iter([100.0, 115.0])  # started at 100s, checkpoint at 115s >= 10s limit
    run_timeout = execute_task(
        db_session,
        enabled,
        business_id=biz_cost.id,
        task_id=task_timeout.id,
        agent_role="research",
        model_client=ScriptedModelClient([]),
        clock=lambda: next(ticks),
    )
    assert run_timeout.status == "failed_timeout"
    assert run_timeout.turns_used == 0


def test_retry_limit_requeues_until_exhausted(db_session, make_settings):
    enabled = _agent_enabled_settings(make_settings)
    owner, biz, task = _setup_business_and_task(
        db_session, slug="retry-test", retry_limit=1
    )
    emergency_stop.clear(db_session, owner_id=owner.user_id, reason="Clear for retry test")

    # Attempt 1 fails -> requeued with retry_count == 1
    run1 = execute_task(
        db_session,
        enabled,
        business_id=biz.id,
        task_id=task.id,
        agent_role="research",
        model_client=ScriptedModelClient([RuntimeError("temporary network glitch")]),
    )
    assert run1.status == "failed_error"
    t_after_1 = db_session.get(Task, task.id)
    assert t_after_1 is not None and t_after_1.status == "queued" and t_after_1.retry_count == 1

    # Attempt 2 fails -> retry_limit reached, marked permanently failed
    run2 = execute_task(
        db_session,
        enabled,
        business_id=biz.id,
        task_id=task.id,
        agent_role="research",
        model_client=ScriptedModelClient([RuntimeError("still failing")]),
    )
    assert run2.status == "failed_error"
    t_after_2 = db_session.get(Task, task.id)
    assert t_after_2 is not None and t_after_2.status == "failed" and t_after_2.retry_count == 1


def test_proposed_external_action_creates_pending_approval_and_halts(
    db_session, make_settings
):
    enabled = _agent_enabled_settings(make_settings)
    owner, biz, task = _setup_business_and_task(db_session, slug="approval-handoff")
    emergency_stop.clear(db_session, owner_id=owner.user_id, reason="Clear for approval handoff")

    run = execute_task(
        db_session,
        enabled,
        business_id=biz.id,
        task_id=task.id,
        agent_role="product",
        model_client=ScriptedModelClient(
            [
                TurnResult(
                    provider="stub",
                    model="configured-product-model",
                    input_tokens=100,
                    output_tokens=80,
                    estimated_cost_usd=Decimal("0.001000"),
                    output_text="Prepared listing draft; requesting owner approval to publish.",
                    done=False,
                    proposed_approval=ProposedApproval(
                        action_type="publish_product",
                        summary="Publish listing for review",
                        payload={"price": "19.99"},
                        idempotency_key="agent-pub-1",
                    ),
                )
            ]
        ),
    )
    assert run.status == "awaiting_approval"
    task_row = db_session.get(Task, task.id)
    assert task_row is not None and task_row.status == "awaiting_approval"

    approvals = db_session.execute(
        select(Approval).where(Approval.business_id == biz.id)
    ).scalars().all()
    assert len(approvals) == 1
    assert approvals[0].status == "pending"
    assert approvals[0].execution_status == "not_executed"
    assert approvals[0].requested_by == "agent:product"


def test_agent_runs_api_honest_empty_state_and_cross_business_isolation(
    client, owner_headers, db_session, make_settings
):
    biz_a = client.post(
        "/api/v1/businesses",
        headers=owner_headers,
        json={"name": "Biz A", "slug": "runs-a", "status": "active"},
    ).json()["id"]
    biz_b = client.post(
        "/api/v1/businesses",
        headers=owner_headers,
        json={"name": "Biz B", "slug": "runs-b", "status": "active"},
    ).json()["id"]

    # Honest empty state
    assert client.get(f"/api/v1/businesses/{biz_a}/agent-runs", headers=owner_headers).json() == []
    assert client.get("/api/v1/portfolio/agent-runs", headers=owner_headers).json() == []

    # Run a task in Business A
    task_a = client.post(
        f"/api/v1/businesses/{biz_a}/tasks",
        headers=owner_headers,
        json={"title": "Research", "task_type": "research"},
    ).json()["id"]
    owner = Owner(user_id=str(OWNER_ID))
    emergency_stop.clear(db_session, owner_id=owner.user_id, reason="Clear for runs API test")
    run = execute_task(
        db_session,
        _agent_enabled_settings(make_settings),
        business_id=uuid.UUID(biz_a),
        task_id=uuid.UUID(task_a),
        agent_role="research",
        model_client=ScriptedModelClient(
            [TurnResult("stub", "configured-research-model", 10, 10, Decimal("0.000200"), "ok")]
        ),
    )

    # Visible under Business A and portfolio, 404 under Business B
    assert len(client.get(f"/api/v1/businesses/{biz_a}/agent-runs", headers=owner_headers).json()) == 1
    assert (
        client.get(f"/api/v1/businesses/{biz_a}/agent-runs/{run.id}", headers=owner_headers).status_code
        == 200
    )
    assert (
        client.get(f"/api/v1/businesses/{biz_b}/agent-runs/{run.id}", headers=owner_headers).status_code
        == 404
    )
    assert len(client.get("/api/v1/portfolio/agent-runs", headers=owner_headers).json()) == 1
