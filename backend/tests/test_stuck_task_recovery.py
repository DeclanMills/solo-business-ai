"""Stuck-task recovery tests (runs on both SQLite and PostgreSQL).

Covers:
* Tasks stuck in ``running`` (with an open ``AgentRun``) or ``claimed`` (no run
  yet) past ``task.timeout_seconds + settings.stuck_task_grace_seconds``.
* Requeueing while ``retry_count < retry_limit`` and failing (plus cancelling
  blocked dependants) once retries are exhausted.
* Audit log entries for recovery events.
* Releasing in-flight budget reservations against both portfolio spend caps and
  per-business monthly budgets so queued work can proceed.
* Guarding ``execute_task`` so a slow/zombie worker cannot overwrite a task or
  run that has already been recovered.
* Concurrent PostgreSQL workers never double-recover the same stuck task.
"""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import threading
from uuid import UUID

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import select
from sqlalchemy.engine import make_url

from app.agents.mock_client import OfflineMockModelClient
from app.agents.models import TurnRequest, TurnResult
from app.agents.orchestrator import (
    get_in_flight_reservations,
    recover_stuck_tasks,
    run_orchestrator_tick,
)
from app.agents.runtime import execute_task
from app.agents.worker import run_worker_once, worker_owner
from app.db.models import AIUsageCost, AgentRun, AuditLog, Task
from app.db.safety import is_safe_test_database_url
from app.db.scope import business_scope
from app.main import create_app
from tests.test_orchestration_and_marketing import (
    _business,
    _business_with_budget,
    _clear_stop,
    _seed_ai_cost,
    _settings,
    _task,
)


def _mark_task_stuck(
    app,
    *,
    business_id: str,
    task_id: str,
    status: str,
    stuck_at: datetime,
    retry_count: int = 0,
    with_open_run: bool = False,
    run_cost: str = "0.000000",
    agent_role: str = "research",
) -> UUID | None:
    session = app.state.session_factory()
    biz_uuid = UUID(business_id)
    task_uuid = UUID(task_id)
    run_id: UUID | None = None
    try:
        with business_scope(session, biz_uuid) as scoped:
            row = scoped.get(Task, task_uuid)
            assert row is not None
            row.status = status
            row.retry_count = retry_count
            row.assigned_agent = agent_role
            row.updated_at = stuck_at
            if with_open_run:
                run = AgentRun(
                    business_id=biz_uuid,
                    task_id=task_uuid,
                    agent_role=agent_role,
                    provider="mock",
                    model="offline-mock-v1",
                    status="running",
                    turns_used=1 if Decimal(run_cost) > 0 else 0,
                    total_input_tokens=0,
                    total_output_tokens=0,
                    total_estimated_cost_usd=Decimal(run_cost),
                    started_at=stuck_at,
                )
                scoped.add(run)
                session.flush()
                run_id = run.id
            session.commit()
    finally:
        session.close()
    return run_id


def test_stuck_running_task_is_recovered_and_requeued(migrated_db, tmp_path, owner_headers):
    settings = _settings(migrated_db, tmp_path / "d", stuck_task_grace_seconds=30)
    app = create_app(settings)
    with TestClient(app) as tc:
        _clear_stop(tc, owner_headers)
        biz = _business(tc, owner_headers, "stuck-running")
        task = _task(
            tc,
            owner_headers,
            biz["id"],
            title="Crashed research task",
            timeout_seconds=60,
            retry_limit=2,
            cost_limit_usd="0.50",
        )

    old_time = datetime.now(timezone.utc) - timedelta(seconds=120)  # > 60 + 30
    run_id = _mark_task_stuck(
        app,
        business_id=biz["id"],
        task_id=task["id"],
        status="running",
        stuck_at=old_time,
        with_open_run=True,
        run_cost="0.100000",
    )
    assert run_id is not None

    owner = worker_owner(settings)
    session = app.state.session_factory()
    try:
        before_res = get_in_flight_reservations(session, settings, owner=owner)
        assert before_res[UUID(biz["id"])] == Decimal("0.40")

        recovered = recover_stuck_tasks(session, settings, owner=owner)
        assert recovered == [UUID(task["id"])]

        after_res = get_in_flight_reservations(session, settings, owner=owner)
        assert after_res.get(UUID(biz["id"]), Decimal("0")) == Decimal("0")

        with business_scope(session, UUID(biz["id"])) as scoped:
            task_row = scoped.get(Task, UUID(task["id"]))
            run_row = scoped.get(AgentRun, run_id)
            assert task_row is not None and run_row is not None
            assert task_row.status == "queued"
            assert task_row.retry_count == 1
            assert run_row.status == "failed_timeout"
            assert run_row.finished_at is not None
            assert run_row.error_message and "recovered" in run_row.error_message.lower()

            audits = list(
                session.execute(
                    scoped.select(AuditLog).where(
                        AuditLog.event_type == "task.recovered_requeued",
                        AuditLog.target_id == task["id"],
                    )
                ).scalars()
            )
            assert len(audits) == 1
            assert audits[0].details["abandoned_run_ids"] == [str(run_id)]
            assert audits[0].details["requeued"] is True
            assert audits[0].details["retry_count"] == 1
    finally:
        session.close()
    app.state.engine.dispose()


def test_stuck_claimed_task_recovers_and_reruns_on_worker_tick(
    migrated_db, tmp_path, owner_headers
):
    settings = _settings(migrated_db, tmp_path / "d", stuck_task_grace_seconds=20)
    app = create_app(settings)
    with TestClient(app) as tc:
        _clear_stop(tc, owner_headers)
        biz = _business(tc, owner_headers, "stuck-claimed")
        task = _task(
            tc,
            owner_headers,
            biz["id"],
            title="Crashed right after claim",
            timeout_seconds=30,
            retry_limit=1,
        )

    _mark_task_stuck(
        app,
        business_id=biz["id"],
        task_id=task["id"],
        status="claimed",
        stuck_at=datetime.now(timezone.utc) - timedelta(seconds=60),  # > 30 + 20
        with_open_run=False,
    )

    result = run_worker_once(app.state.session_factory, settings)
    assert result.status == "ran"
    assert result.task_id == UUID(task["id"])
    assert result.recovered_task_ids == [UUID(task["id"])]
    assert result.run_status == "completed"

    session = app.state.session_factory()
    try:
        with business_scope(session, UUID(biz["id"])) as scoped:
            task_row = scoped.get(Task, UUID(task["id"]))
            assert task_row is not None
            assert task_row.status == "completed"
            assert task_row.retry_count == 1
    finally:
        session.close()
    app.state.engine.dispose()


def test_stuck_task_at_retry_limit_fails_and_cancels_dependants(
    migrated_db, tmp_path, owner_headers
):
    settings = _settings(migrated_db, tmp_path / "d", stuck_task_grace_seconds=10)
    app = create_app(settings)
    with TestClient(app) as tc:
        _clear_stop(tc, owner_headers)
        biz = _business(tc, owner_headers, "stuck-exhausted")
        stuck = _task(
            tc,
            owner_headers,
            biz["id"],
            title="Exhausted research task",
            timeout_seconds=20,
            retry_limit=1,
        )
        dep = _task(
            tc,
            owner_headers,
            biz["id"],
            title="Downstream task",
            task_type="product",
            assigned_agent="product",
            depends_on_task_id=stuck["id"],
        )

    run_id = _mark_task_stuck(
        app,
        business_id=biz["id"],
        task_id=stuck["id"],
        status="running",
        stuck_at=datetime.now(timezone.utc) - timedelta(seconds=45),  # > 20 + 10
        retry_count=1,  # already at retry_limit=1
        with_open_run=True,
    )

    result = run_worker_once(app.state.session_factory, settings)
    assert result.status == "idle"
    assert result.recovered_task_ids == [UUID(stuck["id"])]
    assert result.cancelled_task_ids == [UUID(dep["id"])]

    session = app.state.session_factory()
    try:
        with business_scope(session, UUID(biz["id"])) as scoped:
            stuck_row = scoped.get(Task, UUID(stuck["id"]))
            dep_row = scoped.get(Task, UUID(dep["id"]))
            run_row = scoped.get(AgentRun, run_id)
            assert stuck_row is not None and dep_row is not None and run_row is not None
            assert stuck_row.status == "failed"
            assert stuck_row.retry_count == 1
            assert dep_row.status == "cancelled"
            assert run_row.status == "failed_timeout"

            audits = list(
                session.execute(
                    scoped.select(AuditLog).where(
                        AuditLog.event_type == "task.recovered_failed",
                        AuditLog.target_id == stuck["id"],
                    )
                ).scalars()
            )
            assert len(audits) == 1
            assert audits[0].details["requeued"] is False
    finally:
        session.close()
    app.state.engine.dispose()


def test_in_flight_task_within_timeout_plus_grace_is_not_recovered(
    migrated_db, tmp_path, owner_headers
):
    settings = _settings(migrated_db, tmp_path / "d", stuck_task_grace_seconds=30)
    app = create_app(settings)
    with TestClient(app) as tc:
        _clear_stop(tc, owner_headers)
        biz = _business(tc, owner_headers, "healthy-in-flight")
        task = _task(
            tc,
            owner_headers,
            biz["id"],
            title="Still running",
            timeout_seconds=60,
            retry_limit=2,
        )

    started = datetime.now(timezone.utc) - timedelta(seconds=80)  # < 60 + 30
    run_id = _mark_task_stuck(
        app,
        business_id=biz["id"],
        task_id=task["id"],
        status="running",
        stuck_at=started,
        with_open_run=True,
    )

    owner = worker_owner(settings)
    session = app.state.session_factory()
    try:
        # At t = started + 80s (below 90s threshold): must not touch it.
        assert recover_stuck_tasks(session, settings, owner=owner) == []
        with business_scope(session, UUID(biz["id"])) as scoped:
            assert scoped.get(Task, UUID(task["id"])).status == "running"
            assert scoped.get(AgentRun, run_id).status == "running"

        # Once past threshold (started + 95s >= 90s): recovered.
        recovered = recover_stuck_tasks(
            session, settings, owner=owner, now=started + timedelta(seconds=95)
        )
        assert recovered == [UUID(task["id"])]
    finally:
        session.close()
    app.state.engine.dispose()


@pytest.mark.parametrize("cap_kind", ["portfolio_daily", "business_monthly"])
def test_recovering_stuck_task_releases_budget_reservation_for_queued_work(
    migrated_db, tmp_path, owner_headers, cap_kind
):
    """A stuck task reserves its unspent cost limit and blocks the next task.
    Once the stuck task times out and is recovered, the reservation is released
    and the queued task runs on the very same tick."""
    overrides = (
        {"daily_ai_cost_limit_usd": Decimal("1.00"), "monthly_ai_cost_limit_usd": Decimal("100.00")}
        if cap_kind == "portfolio_daily"
        else {"daily_ai_cost_limit_usd": Decimal("100.00"), "monthly_ai_cost_limit_usd": Decimal("1000.00")}
    )
    settings = _settings(migrated_db, tmp_path / "d", stuck_task_grace_seconds=10, **overrides)
    app = create_app(settings)
    with TestClient(app) as tc:
        _clear_stop(tc, owner_headers)
        budget = "1.00" if cap_kind == "business_monthly" else None
        biz = _business_with_budget(
            tc, owner_headers, f"res-{cap_kind.replace('_', '-')}", budget
        )
        stuck = _task(
            tc,
            owner_headers,
            biz["id"],
            title="Stuck task holding budget",
            cost_limit_usd="0.60",
            timeout_seconds=20,
            retry_limit=0,
        )
        waiting = _task(
            tc,
            owner_headers,
            biz["id"],
            title="Queued task waiting for budget",
            cost_limit_usd="0.60",
            timeout_seconds=20,
            retry_limit=1,
        )

    started = datetime.now(timezone.utc)
    _seed_ai_cost(app, biz["id"], stuck["id"], "0.100000", started)
    _mark_task_stuck(
        app,
        business_id=biz["id"],
        task_id=stuck["id"],
        status="running",
        stuck_at=started,
        with_open_run=True,
        run_cost="0.100000",
    )

    owner = worker_owner(settings)
    session = app.state.session_factory()
    try:
        # While stuck task is still fresh: 0.10 spent + 0.50 reserved + 0.60 needed > 1.00
        blocked = run_orchestrator_tick(
            session, settings, owner=owner, now=started + timedelta(seconds=10)
        )
        assert blocked.status == "spend_cap_reached"
        assert blocked.recovered_task_ids == []

        # After 20s + 10s grace: stuck task fails, $0.50 reservation clears, waiting task runs!
        unblocked = run_orchestrator_tick(
            session, settings, owner=owner, now=started + timedelta(seconds=35)
        )
        assert unblocked.recovered_task_ids == [UUID(stuck["id"])]
        assert unblocked.status == "ran"
        assert unblocked.task_id == UUID(waiting["id"])
        assert unblocked.run_status == "completed"
    finally:
        session.close()
    app.state.engine.dispose()


def test_zombie_worker_does_not_clobber_recovered_task(migrated_db, tmp_path, owner_headers):
    """If another worker recovers a run while a slow model call is still in
    flight, the returning worker records its turn cost but leaves the recovered
    task and run status untouched."""
    settings = _settings(migrated_db, tmp_path / "d", stuck_task_grace_seconds=0)
    app = create_app(settings)
    with TestClient(app) as tc:
        _clear_stop(tc, owner_headers)
        biz = _business(tc, owner_headers, "zombie-guard")
        task = _task(
            tc,
            owner_headers,
            biz["id"],
            title="Slow model call",
            timeout_seconds=10,
            retry_limit=2,
        )

    owner = worker_owner(settings)

    class _RecoverMidTurnClient:
        provider = "mock"

        def __init__(self):
            self._inner = OfflineMockModelClient()

        def run_turn(self, request: TurnRequest) -> TurnResult:
            # Simulate another worker recovering the task while this turn is running.
            other_session = app.state.session_factory()
            try:
                recovered = recover_stuck_tasks(
                    other_session,
                    settings,
                    owner=owner,
                    now=datetime.now(timezone.utc) + timedelta(seconds=60),
                )
                assert recovered == [UUID(task["id"])]
            finally:
                other_session.close()
            result = self._inner.run_turn(request)
            return TurnResult(
                provider=result.provider,
                model=result.model,
                input_tokens=100,
                output_tokens=50,
                estimated_cost_usd=Decimal("0.012345"),
                output_text=result.output_text,
                done=True,
            )

    session = app.state.session_factory()
    try:
        run = execute_task(
            session,
            settings,
            business_id=UUID(biz["id"]),
            task_id=UUID(task["id"]),
            agent_role="research",
            model_client=_RecoverMidTurnClient(),
            model_override="offline-mock-v1",
        )
        assert run.status == "failed_timeout"

        with business_scope(session, UUID(biz["id"])) as scoped:
            task_row = scoped.get(Task, UUID(task["id"]))
            assert task_row is not None
            assert task_row.status == "queued"
            assert task_row.retry_count == 1
            costs = list(session.execute(scoped.select(AIUsageCost)).scalars())
            assert len(costs) == 1
            assert costs[0].estimated_cost_usd == Decimal("0.012345")
    finally:
        session.close()
    app.state.engine.dispose()


def test_concurrent_pg_workers_recover_stuck_task_exactly_once(
    migrated_db, tmp_path, owner_headers
):
    """Two PostgreSQL workers scanning the same stuck task in parallel must
    recover it once, increment retry_count once, and write one audit log."""
    if make_url(migrated_db).get_backend_name() != "postgresql":
        pytest.skip("Concurrent recovery lock test requires PostgreSQL")
    assert is_safe_test_database_url(migrated_db)

    settings = _settings(migrated_db, tmp_path / "d", stuck_task_grace_seconds=10)
    app = create_app(settings)
    with TestClient(app) as tc:
        _clear_stop(tc, owner_headers)
        biz = _business(tc, owner_headers, "pg-concurrent-recover")
        task = _task(
            tc,
            owner_headers,
            biz["id"],
            title="Stuck PG task",
            timeout_seconds=20,
            retry_limit=2,
        )

    _mark_task_stuck(
        app,
        business_id=biz["id"],
        task_id=task["id"],
        status="running",
        stuck_at=datetime.now(timezone.utc) - timedelta(seconds=60),
        with_open_run=True,
    )

    owner = worker_owner(settings)
    barrier = threading.Barrier(2)
    results: list[list[UUID]] = []
    errors: list[BaseException] = []
    lock = threading.Lock()

    def _worker():
        session = app.state.session_factory()
        try:
            barrier.wait(30)
            recovered = recover_stuck_tasks(session, settings, owner=owner)
            with lock:
                results.append(recovered)
        except BaseException as exc:  # noqa: BLE001
            with lock:
                errors.append(exc)
        finally:
            session.close()

    threads = [threading.Thread(target=_worker, daemon=True) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
        assert not t.is_alive()

    assert not errors, errors
    flattened = [tid for r in results for tid in r]
    assert flattened == [UUID(task["id"])]

    session = app.state.session_factory()
    try:
        with business_scope(session, UUID(biz["id"])) as scoped:
            row = scoped.get(Task, UUID(task["id"]))
            assert row is not None
            assert row.status == "queued"
            assert row.retry_count == 1
            audits = list(
                session.execute(
                    scoped.select(AuditLog).where(
                        AuditLog.event_type == "task.recovered_requeued",
                        AuditLog.target_id == task["id"],
                    )
                ).scalars()
            )
            assert len(audits) == 1
    finally:
        session.close()
    app.state.engine.dispose()
