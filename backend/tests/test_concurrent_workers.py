"""Concurrent background-worker safety (PostgreSQL only).

The orchestrator claims work with ``SELECT ... FOR UPDATE SKIP LOCKED`` so that
several workers can share one queue. These tests run two ``run_worker_once``
calls in parallel threads against the same PostgreSQL test database and check:

* every task gets exactly one ``agent_run`` (no task is ever run twice), and
* portfolio-wide spend caps and per-business monthly budgets still hold when
  two workers race for the last bit of budget.

SQLite has no row locks, so these tests are skipped there. Run them with the
throwaway local PostgreSQL described in ``replit.md`` (``TEST_DATABASE_URL``).
"""

from collections import Counter
from datetime import datetime, timezone
from decimal import Decimal
import threading
import time
from uuid import UUID

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.engine import make_url

from app.agents.mock_client import OfflineMockModelClient
from app.agents.models import TurnRequest, TurnResult
from app.agents.orchestrator import _claim_next_runnable
from app.agents.worker import run_worker_once, worker_owner
from app.db.models import AgentRun, AIUsageCost, Task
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

JOIN_TIMEOUT = 30


@pytest.fixture
def pg_db(migrated_db) -> str:
    if make_url(migrated_db).get_backend_name() != "postgresql":
        pytest.skip("Concurrent worker tests require PostgreSQL row locks (SKIP LOCKED)")
    assert is_safe_test_database_url(migrated_db)
    return migrated_db


class _CostingClient:
    """Offline mock client that reports a fixed estimated cost per turn."""

    provider = "mock"

    def __init__(self, cost: str = "0.000000"):
        self._inner = OfflineMockModelClient()
        self._cost = Decimal(cost)

    def run_turn(self, request: TurnRequest) -> TurnResult:
        result = self._inner.run_turn(request)
        return TurnResult(
            provider=result.provider,
            model=result.model,
            input_tokens=result.input_tokens,
            output_tokens=result.output_tokens,
            estimated_cost_usd=self._cost,
            output_text=result.output_text,
            done=True,
            proposed_approval=None,
            web_search_calls=0,
            deliverable_request=None,
        )


class _HoldingClient(_CostingClient):
    """Blocks inside the model call until released, so a run stays in flight
    while the other worker makes its claim/spend decision."""

    def __init__(self, cost: str):
        super().__init__(cost)
        self.release = threading.Event()
        self.entered = 0
        self._lock = threading.Lock()

    def run_turn(self, request: TurnRequest) -> TurnResult:
        with self._lock:
            self.entered += 1
        self.release.wait(JOIN_TIMEOUT)
        return super().run_turn(request)


def _run_parallel(targets) -> None:
    errors: list[BaseException] = []

    def _wrap(fn):
        def _inner():
            try:
                fn()
            except BaseException as exc:  # surface thread failures in the test
                errors.append(exc)

        return _inner

    threads = [threading.Thread(target=_wrap(fn), daemon=True) for fn in targets]
    for t in threads:
        t.start()
    for t in threads:
        t.join(JOIN_TIMEOUT)
        assert not t.is_alive(), "worker thread did not finish"
    assert not errors, errors


def _runs_per_task(app) -> Counter:
    session = app.state.session_factory()
    try:
        return Counter(session.execute(select(AgentRun.task_id)).scalars().all())
    finally:
        session.close()


def test_second_worker_waits_for_first_claim_then_takes_next_task(pg_db, tmp_path, owner_headers):
    """Deterministic check of the claim protocol: while worker A is between
    picking a task and committing its claim, worker B cannot decide (it waits
    on the claim lock). Once A commits, B takes the *next* task, never A's."""
    settings = _settings(pg_db, tmp_path / "d")
    app = create_app(settings)
    with TestClient(app) as tc:
        _clear_stop(tc, owner_headers)
        biz = _business(tc, owner_headers, "lock-biz")
        first = _task(tc, owner_headers, biz["id"], priority=90)
        second = _task(tc, owner_headers, biz["id"], priority=10)

    owner = worker_owner(settings)
    session_a = app.state.session_factory()
    session_b = app.state.session_factory()
    try:
        task_a, _ = _claim_next_runnable(
            session_a, settings, owner=owner, business_id=None, is_pg=True
        )
        assert task_a is not None and str(task_a.id) == first["id"]

        # A's transaction is still open: B must not be able to pick anything yet.
        session_b.execute(text("SET LOCAL lock_timeout = '300ms'"))
        with pytest.raises(OperationalError):
            _claim_next_runnable(session_b, settings, owner=owner, business_id=None, is_pg=True)
        session_b.rollback()

        # A commits its claim (as run_orchestrator_tick does).
        with business_scope(session_a, task_a.business_id) as scoped:
            row = scoped.get(Task, task_a.id)
            row.status = "claimed"
            session_a.commit()

        task_b, _ = _claim_next_runnable(
            session_b, settings, owner=owner, business_id=None, is_pg=True
        )
        assert task_b is not None and str(task_b.id) == second["id"]
    finally:
        session_a.rollback()
        session_b.rollback()
        session_a.close()
        session_b.close()
    app.state.engine.dispose()


def test_parallel_workers_run_each_task_exactly_once(pg_db, tmp_path, owner_headers):
    task_count = 12
    settings = _settings(
        pg_db,
        tmp_path / "d",
        daily_ai_cost_limit_usd=Decimal("100.00"),
        monthly_ai_cost_limit_usd=Decimal("1000.00"),
    )
    app = create_app(settings)
    with TestClient(app) as tc:
        _clear_stop(tc, owner_headers)
        businesses = [_business(tc, owner_headers, f"race-{i}") for i in range(3)]
        task_ids = {
            _task(
                tc,
                owner_headers,
                businesses[i % len(businesses)]["id"],
                title=f"Research opportunity {i}",
                cost_limit_usd="0.50",
                priority=50,
            )["id"]
            for i in range(task_count)
        }

    client = _CostingClient()
    start = threading.Barrier(2)
    results: dict[str, list] = {"a": [], "b": []}

    def _worker(name: str):
        def _loop():
            start.wait(JOIN_TIMEOUT)
            # Each worker keeps ticking until the queue is drained.
            for _ in range(task_count * 4):
                result = run_worker_once(app.state.session_factory, settings, model_client=client)
                results[name].append(result)
                if result.status == "idle":
                    return
                assert result.status == "ran", result.message

        return _loop

    _run_parallel([_worker("a"), _worker("b")])

    ran = [r for r in results["a"] + results["b"] if r.status == "ran"]
    ran_task_ids = [str(r.task_id) for r in ran]
    # Completed research also queues Portfolio Manager evaluations, which the
    # workers pick up too; every one of them must also run exactly once.
    runs = _runs_per_task(app)
    assert runs, "no agent runs recorded"
    duplicates = {task_id: n for task_id, n in runs.items() if n != 1}
    assert not duplicates, f"tasks run more than once: {duplicates}"
    assert len(ran_task_ids) == len(set(ran_task_ids))
    assert task_ids <= {str(t) for t in runs}
    assert sum(runs.values()) == len(ran)
    # Both workers actually took part in draining the queue.
    assert any(r.status == "ran" for r in results["a"])
    assert any(r.status == "ran" for r in results["b"])

    session = app.state.session_factory()
    try:
        # Nothing is left half-claimed; queued leftovers only wait on the Approval Inbox.
        stuck = session.execute(
            select(func.count()).select_from(Task).where(Task.status.in_(("claimed", "running")))
        ).scalar_one()
        assert stuck == 0
    finally:
        session.close()
    app.state.engine.dispose()


@pytest.mark.parametrize("cap_kind", ["portfolio_daily", "business_monthly"])
def test_spend_caps_hold_when_two_workers_race(pg_db, tmp_path, owner_headers, cap_kind):
    """Remaining budget covers exactly one 0.50 task. Two workers race while the
    first run is still in flight (its cost not yet recorded): only one may start."""
    overrides = (
        {"daily_ai_cost_limit_usd": Decimal("1.00"), "monthly_ai_cost_limit_usd": Decimal("100.00")}
        if cap_kind == "portfolio_daily"
        else {"daily_ai_cost_limit_usd": Decimal("100.00"), "monthly_ai_cost_limit_usd": Decimal("1000.00")}
    )
    settings = _settings(pg_db, tmp_path / "d", **overrides)
    app = create_app(settings)
    with TestClient(app) as tc:
        _clear_stop(tc, owner_headers)
        budget = "1.00" if cap_kind == "business_monthly" else None
        biz = _business_with_budget(tc, owner_headers, f"race-cap-{cap_kind.replace('_', '-')}", budget)
        tasks = [
            _task(tc, owner_headers, biz["id"], title=f"Research idea {i}", cost_limit_usd="0.50")
            for i in range(3)
        ]
        _seed_ai_cost(app, biz["id"], tasks[0]["id"], "0.500000", datetime.now(timezone.utc))

    client = _HoldingClient(cost="0.400000")
    start = threading.Barrier(2)
    results: list = []
    done = threading.Event()

    def _worker():
        start.wait(JOIN_TIMEOUT)
        results.append(run_worker_once(app.state.session_factory, settings, model_client=client))
        done.set()

    def _releaser():
        # Hold the first run in flight until the other worker has decided, or
        # until both workers are inside a model call (i.e. the cap was broken).
        deadline = time.monotonic() + JOIN_TIMEOUT
        while time.monotonic() < deadline and not done.is_set() and client.entered < 2:
            time.sleep(0.02)
        client.release.set()

    _run_parallel([_worker, _worker, _releaser])

    statuses = sorted(r.status for r in results)
    assert statuses == ["ran", "spend_cap_reached"], [r.message for r in results]
    assert client.entered == 1

    runs = _runs_per_task(app)
    assert sum(runs.values()) == 1

    session = app.state.session_factory()
    try:
        total = session.execute(
            select(func.coalesce(func.sum(AIUsageCost.estimated_cost_usd), 0)).where(
                AIUsageCost.business_id == UUID(biz["id"])
            )
        ).scalar_one()
        assert Decimal(str(total)) <= Decimal("1.00")
        statuses_by_task = {
            str(t.id): t.status for t in session.execute(select(Task)).scalars()
        }
        original = sorted(statuses_by_task[t["id"]] for t in tasks)
        assert original == ["completed", "queued", "queued"]  # the rest wait for budget
    finally:
        session.close()
    app.state.engine.dispose()
