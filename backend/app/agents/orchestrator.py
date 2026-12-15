"""Portfolio Manager orchestration (Milestone 8).

Pipeline (business-type-agnostic)::

    Research -> Portfolio Manager (evaluates, ranks, assigns) -> Product -> Marketing -> Approval Inbox
    Finance (deterministic report, no LLM) -> memory + every agent's context
    Growth (reviews actual performance) -> Portfolio Manager (decides) -> new work

The Portfolio Manager is the central dispatcher: agents never hand work to each
other directly. After a Research task completes, the orchestrator queues a
Portfolio Manager evaluation task. The Portfolio Manager's ``task_assignments``
decision creates the downstream Product/Marketing tasks with explicit
dependencies, parent-task lineage and priorities.

Safety rules enforced on every tick
-----------------------------------
* Global emergency stop + ``AGENT_EXECUTION_ENABLED`` (fresh DB read).
* Paused/archived businesses are skipped.
* Portfolio-wide **daily** and **monthly** estimated AI spend caps: a task is
  only started if its own cost limit fits inside the remaining budget.
* Per-business **monthly** estimated AI budget (``businesses.monthly_budget_usd``,
  optional): tasks of a business whose remaining budget cannot cover the task's
  cost limit are skipped so other businesses keep running.
* Per-task cost/turn/timeout/retry limits (enforced by ``execute_task``).
* Loop prevention: ``MAX_WORKFLOW_DEPTH``, ``MAX_AGENT_TASKS_PER_BUSINESS_PER_DAY``
  and ``MAX_ASSIGNMENTS_PER_DECISION``; dependencies may only point backwards.
* Standing permission ``STANDING_AUTO_HANDOVER_ENABLED`` (default false): when
  off, every assignment plan waits in the Approval Inbox. External publishing
  and spending ALWAYS go through the Approval Inbox regardless.
* Approving an approval resumes the waiting task (marks it completed), which
  unblocks dependants; rejecting it cancels the task and its dependants.
"""

from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from uuid import UUID

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session, aliased

from app.agents.assignments import AssignmentDecision, extract_assignment_decision
from app.agents.factory import build_model_client, resolve_model_for_provider
from app.agents.image_client import ImageClient
from app.agents.growth import extract_growth_proposals, render_proposals_for_pm
from app.agents.models import (
    AGENT_ROLE_VALUES,
    DETERMINISTIC_ROLES,
    AgentModelClient,
    ModelConfigurationError,
)
from app.agents.runtime import TaskNotClaimableError, execute_task
from app.auth.owner import Owner
from app.config import Settings
from app.db.models import (
    AIUsageCost,
    AgentRun,
    Approval,
    AuditLog,
    Business,
    Task,
)
from app.db.scope import business_scope, owner_portfolio_scope
from app.services import emergency_stop
from app.services.emergency_stop import (
    CapabilityDisabledError,
    EmergencyStopActiveError,
)

UPSTREAM_CONTEXT_CHARS = 6000
PM_EVALUATION_TASK_TYPE = "portfolio_evaluation"
ASSIGNMENT_PLAN_ACTION = "task_assignment_plan"


# ---------------------------------------------------------------------------
# Spend caps
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SpendStatus:
    spent_today_usd: Decimal
    spent_month_usd: Decimal
    daily_limit_usd: Decimal
    monthly_limit_usd: Decimal

    @property
    def daily_remaining_usd(self) -> Decimal:
        if self.daily_limit_usd <= 0:
            return self.monthly_remaining_usd
        return max(Decimal("0"), self.daily_limit_usd - self.spent_today_usd)

    @property
    def monthly_remaining_usd(self) -> Decimal:
        return max(Decimal("0"), self.monthly_limit_usd - self.spent_month_usd)

    def can_afford(self, amount: Decimal) -> bool:
        daily_ok = self.daily_limit_usd <= 0 or amount <= self.daily_remaining_usd
        return daily_ok and amount <= self.monthly_remaining_usd


def _day_and_month_start(now: datetime) -> tuple[datetime, datetime]:
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return day, day.replace(day=1)


def _sum_ai_cost_since(session: Session, since: datetime) -> Decimal:
    total = session.execute(
        select(func.coalesce(func.sum(AIUsageCost.estimated_cost_usd), 0)).where(
            AIUsageCost.recorded_at >= since
        )
    ).scalar_one()
    return Decimal(str(total)).quantize(Decimal("0.000001"))


def get_spend_status(
    session: Session, settings: Settings, *, owner: Owner, now: datetime | None = None
) -> SpendStatus:
    """Portfolio-wide ESTIMATED AI usage (never actual financial entries)."""
    now = now or datetime.now(timezone.utc)
    day_start, month_start = _day_and_month_start(now)
    with owner_portfolio_scope(session, owner=owner):
        today = _sum_ai_cost_since(session, day_start)
        month = _sum_ai_cost_since(session, month_start)
    return SpendStatus(
        spent_today_usd=today,
        spent_month_usd=month,
        daily_limit_usd=settings.daily_ai_cost_limit_usd,
        monthly_limit_usd=settings.monthly_ai_cost_limit_usd,
    )


@dataclass(frozen=True)
class BusinessBudgetStatus:
    """One business's ESTIMATED AI usage this month vs. its own monthly budget."""

    business_id: UUID
    business_name: str
    business_status: str
    monthly_budget_usd: Decimal | None
    spent_month_usd: Decimal

    @property
    def monthly_remaining_usd(self) -> Decimal | None:
        if self.monthly_budget_usd is None:
            return None
        return max(Decimal("0"), self.monthly_budget_usd - self.spent_month_usd)

    @property
    def budget_reached(self) -> bool:
        remaining = self.monthly_remaining_usd
        return remaining is not None and remaining <= 0

    def can_afford(self, amount: Decimal) -> bool:
        remaining = self.monthly_remaining_usd
        return remaining is None or amount <= remaining


def _business_month_spend(
    session: Session, month_start: datetime, business_ids: list[UUID] | None = None
) -> dict[UUID, Decimal]:
    stmt = (
        select(
            AIUsageCost.business_id,
            func.coalesce(func.sum(AIUsageCost.estimated_cost_usd), 0),
        )
        .where(AIUsageCost.recorded_at >= month_start)
        .group_by(AIUsageCost.business_id)
    )
    if business_ids is not None:
        stmt = stmt.where(AIUsageCost.business_id.in_(business_ids))
    return {
        biz_id: Decimal(str(total)).quantize(Decimal("0.000001"))
        for biz_id, total in session.execute(stmt).all()
    }


def get_business_budget_statuses(
    session: Session,
    *,
    owner: Owner,
    business_ids: list[UUID] | None = None,
    now: datetime | None = None,
) -> dict[UUID, BusinessBudgetStatus]:
    """Per-business ESTIMATED AI usage this month (never actual financial entries)."""
    now = now or datetime.now(timezone.utc)
    _, month_start = _day_and_month_start(now)
    with owner_portfolio_scope(session, owner=owner):
        stmt = select(Business.id, Business.name, Business.status, Business.monthly_budget_usd)
        if business_ids is not None:
            stmt = stmt.where(Business.id.in_(business_ids))
        businesses = session.execute(stmt.order_by(Business.name)).all()
        spent = _business_month_spend(session, month_start, business_ids)
    return {
        biz_id: BusinessBudgetStatus(
            business_id=biz_id,
            business_name=name,
            business_status=status,
            monthly_budget_usd=budget,
            spent_month_usd=spent.get(biz_id, Decimal("0.000000")),
        )
        for biz_id, name, status, budget in businesses
    }


def task_cost_limit(task: Task, settings: Settings) -> Decimal:
    if resolve_task_role(task) in DETERMINISTIC_ROLES:
        return Decimal("0")  # Finance Agent never calls a model, so it never spends.
    return Decimal(
        task.cost_limit_usd
        if task.cost_limit_usd is not None
        else settings.default_task_cost_limit_usd
    )


IN_FLIGHT_TASK_STATUSES = ("claimed", "running")
# Key for the transaction-level advisory lock that serialises the claim + spend
# decision across concurrent workers on PostgreSQL ("SBAI" + "CLM").
CLAIM_ADVISORY_LOCK_KEY = 0x5342_4149_434C_4D


def get_in_flight_reservations(
    session: Session, settings: Settings, *, owner: Owner
) -> dict[UUID, Decimal]:
    """Budget still reserved by tasks another worker has claimed or is running.

    A run only records its estimated cost turn by turn, so until it finishes the
    spend totals under-count it. Each in-flight task therefore reserves the part
    of its cost limit that its running agent run has not recorded yet. Returned
    per business; never negative.
    """
    run_cost = (
        select(
            AgentRun.task_id.label("task_id"),
            func.coalesce(func.sum(AgentRun.total_estimated_cost_usd), 0).label("recorded"),
        )
        .where(AgentRun.status == "running")
        .group_by(AgentRun.task_id)
        .subquery()
    )
    with owner_portfolio_scope(session, owner=owner):
        rows = session.execute(
            select(Task.business_id, Task.cost_limit_usd, run_cost.c.recorded)
            .outerjoin(run_cost, run_cost.c.task_id == Task.id)
            .where(Task.status.in_(IN_FLIGHT_TASK_STATUSES))
        ).all()
    reserved: dict[UUID, Decimal] = {}
    for biz_id, limit, recorded in rows:
        cap = Decimal(limit if limit is not None else settings.default_task_cost_limit_usd)
        left = max(Decimal("0"), cap - Decimal(str(recorded or 0)))
        reserved[biz_id] = reserved.get(biz_id, Decimal("0")) + left
    return reserved


# ---------------------------------------------------------------------------
# Task selection
# ---------------------------------------------------------------------------


@dataclass
class TickResult:
    status: str  # idle | ran | blocked | spend_cap_reached | error
    message: str
    business_id: UUID | None = None
    task_id: UUID | None = None
    agent_role: str | None = None
    run_id: UUID | None = None
    run_status: str | None = None
    created_task_ids: list[UUID] = field(default_factory=list)
    cancelled_task_ids: list[UUID] = field(default_factory=list)
    recovered_task_ids: list[UUID] = field(default_factory=list)
    approval_id: UUID | None = None


def _as_utc(dt: datetime) -> datetime:
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def stuck_task_timeout_seconds(task: Task, settings: Settings) -> int:
    """Maximum seconds a claimed/running task may stay in-flight before recovery."""
    base = task.timeout_seconds or settings.default_task_timeout_seconds
    return int(base) + settings.stuck_task_grace_seconds


def recover_stuck_tasks(
    session: Session,
    settings: Settings,
    *,
    owner: Owner,
    business_id: UUID | None = None,
    now: datetime | None = None,
) -> list[UUID]:
    """Detect and recover tasks left in ``claimed``/``running`` by a crashed worker.

    Any in-flight task whose elapsed time (from its open ``AgentRun.started_at``
    when present, else ``Task.updated_at``) is at least
    ``task.timeout_seconds + settings.stuck_task_grace_seconds`` is recovered:

    * Open ``AgentRun`` rows (``status == "running"``) are marked
      ``failed_timeout`` with ``finished_at = now``.
    * The task is requeued (incrementing ``retry_count``) if
      ``retry_count < retry_limit``, otherwise marked ``failed``.
    * An ``AuditLog`` entry is written and the task's budget reservation is
      released automatically because it is no longer in-flight.

    On PostgreSQL each candidate is locked with ``FOR UPDATE SKIP LOCKED`` so
    concurrent workers never double-recover the same task.
    """
    now = _as_utc(now or datetime.now(timezone.utc))
    is_pg = session.get_bind().dialect.name == "postgresql"

    with owner_portfolio_scope(session, owner=owner):
        stmt = (
            select(Task.id, Task.business_id)
            .where(Task.status.in_(IN_FLIGHT_TASK_STATUSES))
            .order_by(Task.updated_at.asc(), Task.id.asc())
        )
        if business_id is not None:
            stmt = stmt.where(Task.business_id == business_id)
        candidates = session.execute(stmt).all()

    recovered: list[UUID] = []
    for task_id, biz_id in candidates:
        with business_scope(session, biz_id) as scoped:
            row_stmt = scoped.select(Task).where(Task.id == task_id)
            if is_pg:
                row_stmt = row_stmt.with_for_update(skip_locked=True)
            row = session.execute(row_stmt).scalar_one_or_none()
            if row is None or row.status not in IN_FLIGHT_TASK_STATUSES:
                if is_pg:
                    session.rollback()
                continue

            open_runs = list(
                session.execute(
                    scoped.select(AgentRun)
                    .where(AgentRun.task_id == row.id, AgentRun.status == "running")
                    .order_by(AgentRun.started_at.asc())
                )
                .scalars()
                .all()
            )
            ref_time = (
                max(_as_utc(r.started_at) for r in open_runs)
                if open_runs
                else _as_utc(row.updated_at)
            )
            threshold = stuck_task_timeout_seconds(row, settings)
            elapsed = (now - ref_time).total_seconds()
            if elapsed < threshold:
                if is_pg:
                    session.rollback()
                continue

            previous_status = row.status
            for open_run in open_runs:
                open_run.status = "failed_timeout"
                open_run.error_message = (
                    f"Abandoned run recovered after {int(elapsed)}s "
                    f"(threshold {threshold}s); worker likely crashed mid-run."
                )
                open_run.finished_at = now

            will_retry = row.retry_count < row.retry_limit
            if will_retry:
                row.retry_count += 1
                row.status = "queued"
                event_type = "task.recovered_requeued"
            else:
                row.status = "failed"
                event_type = "task.recovered_failed"
            row.updated_at = now

            _audit(
                scoped,
                business_id=biz_id,
                event_type=event_type,
                target_type="task",
                target_id=str(row.id),
                details={
                    "previous_status": previous_status,
                    "new_status": row.status,
                    "abandoned_run_ids": [str(r.id) for r in open_runs],
                    "elapsed_seconds": round(elapsed, 1),
                    "threshold_seconds": threshold,
                    "retry_count": row.retry_count,
                    "retry_limit": row.retry_limit,
                    "requeued": will_retry,
                },
            )
            session.commit()
        recovered.append(task_id)

    return recovered


def resolve_task_role(task: Task) -> str | None:
    """Map a task to the agent that should run it."""
    if task.assigned_agent in AGENT_ROLE_VALUES:
        return task.assigned_agent
    if task.task_type in AGENT_ROLE_VALUES:
        return task.task_type
    if task.task_type == PM_EVALUATION_TASK_TYPE:
        return "portfolio_manager"
    return None


def _audit(
    scoped,
    *,
    business_id: UUID,
    event_type: str,
    target_type: str,
    target_id: str,
    details: dict,
    actor_type: str = "system",
    actor_id: str = "orchestrator",
) -> None:
    scoped.add(
        AuditLog(
            business_id=business_id,
            actor_type=actor_type,
            actor_id=actor_id,
            event_type=event_type,
            target_type=target_type,
            target_id=target_id,
            details=details,
            created_at=datetime.now(timezone.utc),
        )
    )


def cancel_blocked_dependants(
    session: Session, *, owner: Owner, business_id: UUID | None = None
) -> list[UUID]:
    """Cancel queued tasks whose dependency failed or was cancelled (transitively)."""
    cancelled: list[UUID] = []
    while True:
        dep = aliased(Task)
        with owner_portfolio_scope(session, owner=owner):
            stmt = (
                select(Task.id, Task.business_id, dep.id, dep.status)
                .join(dep, dep.id == Task.depends_on_task_id)
                .where(Task.status == "queued", dep.status.in_(("failed", "cancelled")))
            )
            if business_id is not None:
                stmt = stmt.where(Task.business_id == business_id)
            rows = session.execute(stmt).all()
        if not rows:
            return cancelled
        for task_id, biz_id, dep_id, dep_status in rows:
            with business_scope(session, biz_id) as scoped:
                row = scoped.get(Task, task_id)
                if row is None or row.status != "queued":
                    continue
                row.status = "cancelled"
                row.updated_at = datetime.now(timezone.utc)
                _audit(
                    scoped,
                    business_id=biz_id,
                    event_type="task.cancelled_dependency_unmet",
                    target_type="task",
                    target_id=str(task_id),
                    details={"depends_on_task_id": str(dep_id), "dependency_status": dep_status},
                )
                session.commit()
            cancelled.append(task_id)


def _runnable_tasks_stmt(business_id: UUID | None):
    dep = aliased(Task)
    stmt = (
        select(Task)
        .join(Business, Business.id == Task.business_id)
        .outerjoin(dep, dep.id == Task.depends_on_task_id)
        .where(
            Task.status == "queued",
            Business.status.notin_(("paused", "archived")),
            (Task.depends_on_task_id.is_(None)) | (dep.status == "completed"),
        )
        .order_by(Task.priority.desc(), Task.created_at.asc())
    )
    if business_id is not None:
        stmt = stmt.where(Task.business_id == business_id)
    return stmt


def list_runnable_tasks(
    session: Session, *, owner: Owner, business_id: UUID | None = None, limit: int = 50
) -> list[Task]:
    with owner_portfolio_scope(session, owner=owner):
        return list(session.execute(_runnable_tasks_stmt(business_id).limit(limit)).scalars().all())


CLAIM_CANDIDATE_BATCH = 50


@dataclass(frozen=True)
class BudgetBlocked:
    """Plain snapshot (no ORM objects) of runnable work skipped for business budget."""

    business_id: UUID
    task_id: UUID
    agent_role: str | None
    business_name: str
    monthly_budget_usd: Decimal | None
    monthly_remaining_usd: Decimal | None
    cost_limit_usd: Decimal
    blocked_business_names: tuple[str, ...]


def _claim_next_runnable(
    session: Session,
    settings: Settings,
    *,
    owner: Owner,
    business_id: UUID | None,
    is_pg: bool,
) -> tuple[Task | None, BudgetBlocked | None]:
    """Pick the highest-priority runnable task whose business budget can cover it.

    Candidates are scanned in priority order in batches until an affordable one
    is found, so a long queue from an over-budget business can never starve
    other businesses. Returns ``(task, blocked)`` where ``blocked`` describes the
    first skipped candidate when no affordable task exists.
    """
    if is_pg:
        # Serialise "read spend -> pick task -> mark claimed" across workers. The
        # lock is transaction-scoped: it is released when the caller commits the
        # claim (or rolls back), so model calls still run in parallel.
        session.execute(
            text("SELECT pg_advisory_xact_lock(:key)"), {"key": CLAIM_ADVISORY_LOCK_KEY}
        )
    budgets = {
        b.business_id: b for b in get_business_budget_statuses(session, owner=owner).values()
    }
    reserved = get_in_flight_reservations(session, settings, owner=owner)
    first_blocked: tuple[Task, BusinessBudgetStatus, Decimal] | None = None
    blocked_names: set[str] = set()
    offset = 0
    while True:
        with owner_portfolio_scope(session, owner=owner):
            candidates = list(
                session.execute(
                    _runnable_tasks_stmt(business_id)
                    .order_by(Task.id.asc())
                    .offset(offset)
                    .limit(CLAIM_CANDIDATE_BATCH)
                ).scalars().all()
            )
        if not candidates:
            break
        offset += len(candidates)
        for cand in candidates:
            budget = budgets.get(cand.business_id)
            cost = task_cost_limit(cand, settings)
            in_flight = reserved.get(cand.business_id, Decimal("0"))
            if budget is not None and not budget.can_afford(cost + in_flight):
                blocked_names.add(budget.business_name)
                if first_blocked is None:
                    first_blocked = (cand, budget, cost)
                continue
            if not is_pg:
                return cand, None
            with owner_portfolio_scope(session, owner=owner):
                locked = session.execute(
                    _runnable_tasks_stmt(None)
                    .where(Task.id == cand.id)
                    .with_for_update(skip_locked=True, of=Task)
                ).scalar_one_or_none()
            if locked is not None:
                return locked, None
        if len(candidates) < CLAIM_CANDIDATE_BATCH:
            break
    if first_blocked is None:
        return None, None
    task, budget, cost = first_blocked
    return None, BudgetBlocked(
        business_id=task.business_id,
        task_id=task.id,
        agent_role=resolve_task_role(task),
        business_name=budget.business_name,
        monthly_budget_usd=budget.monthly_budget_usd,
        monthly_remaining_usd=budget.monthly_remaining_usd,
        cost_limit_usd=cost,
        blocked_business_names=tuple(sorted(blocked_names)),
    )


# ---------------------------------------------------------------------------
# Child-task creation with loop prevention
# ---------------------------------------------------------------------------


def _agent_tasks_created_today(session: Session, scoped, business_id: UUID) -> int:
    day_start, _ = _day_and_month_start(datetime.now(timezone.utc))
    return int(
        session.execute(
            select(func.count())
            .select_from(Task)
            .where(
                Task.business_id == business_id,
                Task.parent_task_id.is_not(None),
                Task.created_at >= day_start,
            )
        ).scalar_one()
    )


def _loop_guard_ok(
    session: Session,
    scoped,
    settings: Settings,
    *,
    business_id: UUID,
    parent: Task,
    requested: int,
) -> tuple[int, str | None]:
    """Return (allowed_count, refusal_reason)."""
    depth = parent.workflow_depth + 1
    if depth > settings.max_workflow_depth:
        return 0, f"workflow depth {depth} exceeds MAX_WORKFLOW_DEPTH={settings.max_workflow_depth}"
    created = _agent_tasks_created_today(session, scoped, business_id)
    remaining = settings.max_agent_tasks_per_business_per_day - created
    if remaining <= 0:
        return 0, (
            "daily agent-created task cap reached "
            f"(MAX_AGENT_TASKS_PER_BUSINESS_PER_DAY={settings.max_agent_tasks_per_business_per_day})"
        )
    if requested > remaining:
        return remaining, "daily agent-created task cap partially reached"
    return requested, None


def _new_child_task(
    parent: Task,
    *,
    title: str,
    description: str,
    role: str,
    task_type: str,
    priority: int,
    depends_on_task_id: UUID | None,
    now: datetime,
) -> Task:
    return Task(
        business_id=parent.business_id,
        product_id=parent.product_id,
        title=title[:200],
        description=description,
        task_type=task_type,
        status="queued",
        assigned_agent=role,
        cost_limit_usd=parent.cost_limit_usd,
        max_turns=parent.max_turns,
        timeout_seconds=parent.timeout_seconds,
        retry_limit=parent.retry_limit,
        retry_count=0,
        parent_task_id=parent.id,
        depends_on_task_id=depends_on_task_id,
        priority=max(0, min(100, priority)),
        workflow_depth=parent.workflow_depth + 1,
        created_at=now,
        updated_at=now,
    )


def create_portfolio_evaluation_task(
    session: Session,
    settings: Settings,
    *,
    research_task: Task,
    research_output: str,
    title: str | None = None,
    description: str | None = None,
    attempted: str = "portfolio_evaluation",
) -> Task | None:
    """Queue a Portfolio Manager evaluation of completed upstream work.

    Used for Research -> PM and Growth -> PM. ``research_task`` is the upstream
    (parent) task whatever its role.
    """
    business_id = research_task.business_id
    now = datetime.now(timezone.utc)
    with business_scope(session, business_id) as scoped:
        allowed, reason = _loop_guard_ok(
            session, scoped, settings, business_id=business_id, parent=research_task, requested=1
        )
        if allowed < 1:
            _audit(
                scoped,
                business_id=business_id,
                event_type="orchestrator.loop_guard",
                target_type="task",
                target_id=str(research_task.id),
                details={"reason": reason, "attempted": attempted},
            )
            session.commit()
            return None
        pm_task = _new_child_task(
            research_task,
            title=title or f"Evaluate & assign: {research_task.title}",
            description=description
            or (
                "Evaluate the completed research below for this business. Decide whether to "
                "proceed, rank the opportunity, and assign the internal follow-up work "
                "(product build, then marketing) using a task_assignments block.\n\n"
                f"Research findings:\n{research_output[:UPSTREAM_CONTEXT_CHARS]}"
            ),
            role="portfolio_manager",
            task_type=PM_EVALUATION_TASK_TYPE,
            priority=research_task.priority,
            depends_on_task_id=research_task.id,
            now=now,
        )
        scoped.add(pm_task)
        session.flush()
        _audit(
            scoped,
            business_id=business_id,
            event_type="task.auto_handover",
            target_type="task",
            target_id=str(pm_task.id),
            details={
                "source_task_id": str(research_task.id),
                "source_role": research_task.assigned_agent or research_task.task_type,
                "target_role": "portfolio_manager",
                "workflow_depth": pm_task.workflow_depth,
            },
        )
        session.commit()
    return pm_task


def apply_assignment_decision(
    session: Session,
    settings: Settings,
    *,
    pm_task: Task,
    decision: AssignmentDecision,
    pm_run_status: str,
) -> tuple[list[UUID], UUID | None]:
    """Create the Portfolio Manager's assigned tasks; gate them behind approval if required.

    Returns (created_task_ids, approval_id_or_None).
    """
    business_id = pm_task.business_id
    now = datetime.now(timezone.utc)
    created: list[Task] = []
    approval_id: UUID | None = None

    with business_scope(session, business_id) as scoped:
        if decision.decision == "reject" or not decision.assignments:
            _audit(
                scoped,
                business_id=business_id,
                event_type="orchestrator.opportunity_rejected",
                target_type="task",
                target_id=str(pm_task.id),
                details={"decision": decision.decision, "rationale": decision.rationale},
                actor_type="agent",
                actor_id="agent:portfolio_manager",
            )
            session.commit()
            return [], None

        allowed, reason = _loop_guard_ok(
            session,
            scoped,
            settings,
            business_id=business_id,
            parent=pm_task,
            requested=len(decision.assignments),
        )
        if reason:
            _audit(
                scoped,
                business_id=business_id,
                event_type="orchestrator.loop_guard",
                target_type="task",
                target_id=str(pm_task.id),
                details={
                    "reason": reason,
                    "requested": len(decision.assignments),
                    "allowed": allowed,
                },
            )
        upstream = (pm_task.description or "")[:UPSTREAM_CONTEXT_CHARS]
        for index, assignment in enumerate(decision.assignments[:allowed]):
            if assignment.depends_on is not None and assignment.depends_on < len(created):
                depends_on_id = created[assignment.depends_on].id
            else:
                depends_on_id = pm_task.id
            description = (
                f"{assignment.description}\n\n"
                f"Portfolio Manager rationale: {decision.rationale or 'n/a'}\n\n"
                f"Context from the Portfolio Manager evaluation:\n{upstream}"
            )
            task_type = "product" if assignment.role == "product" else assignment.role
            child = _new_child_task(
                pm_task,
                title=assignment.title,
                description=description,
                role=assignment.role,
                task_type=task_type,
                priority=assignment.priority,
                depends_on_task_id=depends_on_id,
                now=now,
            )
            scoped.add(child)
            session.flush()
            created.append(child)
            _audit(
                scoped,
                business_id=business_id,
                event_type="task.assigned_by_portfolio_manager",
                target_type="task",
                target_id=str(child.id),
                details={
                    "role": assignment.role,
                    "priority": child.priority,
                    "parent_task_id": str(pm_task.id),
                    "depends_on_task_id": str(depends_on_id),
                    "workflow_depth": child.workflow_depth,
                    "index": index,
                },
                actor_type="agent",
                actor_id="agent:portfolio_manager",
            )

        needs_gate = not settings.standing_auto_handover_enabled and created
        pm_row = scoped.get(Task, pm_task.id)
        if needs_gate and pm_row is not None and pm_run_status == "completed":
            approval = Approval(
                business_id=business_id,
                task_id=pm_task.id,
                action_type=ASSIGNMENT_PLAN_ACTION,
                summary=(
                    f"Portfolio Manager proposes {len(created)} internal task(s): "
                    + "; ".join(f"{t.assigned_agent}: {t.title}" for t in created)
                    + ". Approve to let the background worker run them."
                )[:1000],
                payload={
                    "task_ids": [str(t.id) for t in created],
                    "roles": [t.assigned_agent for t in created],
                    "rationale": decision.rationale,
                    "internal_only": True,
                },
                status="pending",
                requested_by="agent:portfolio_manager",
                idempotency_key=f"assignment-plan-{pm_task.id}",
                execution_status="not_executed",
                created_at=now,
            )
            scoped.add(approval)
            session.flush()
            approval_id = approval.id
            pm_row.status = "awaiting_approval"
            pm_row.updated_at = now
            _audit(
                scoped,
                business_id=business_id,
                event_type="approval.requested",
                target_type="approval",
                target_id=str(approval.id),
                details={
                    "action_type": ASSIGNMENT_PLAN_ACTION,
                    "task_id": str(pm_task.id),
                    "standing_auto_handover_enabled": False,
                },
                actor_type="agent",
                actor_id="agent:portfolio_manager",
            )
        elif created:
            _audit(
                scoped,
                business_id=business_id,
                event_type="orchestrator.assignments_auto_queued",
                target_type="task",
                target_id=str(pm_task.id),
                details={
                    "task_ids": [str(t.id) for t in created],
                    "standing_auto_handover_enabled": settings.standing_auto_handover_enabled,
                },
            )
        session.commit()
    return [t.id for t in created], approval_id


def _attach_upstream_context(session: Session, task: Task) -> None:
    """Append the dependency's latest output to the task description before it runs."""
    if task.depends_on_task_id is None:
        return
    with business_scope(session, task.business_id) as scoped:
        dep = scoped.get(Task, task.depends_on_task_id)
        latest = session.execute(
            scoped.select(AgentRun)
            .where(AgentRun.task_id == task.depends_on_task_id)
            .order_by(AgentRun.started_at.desc())
            .limit(1)
        ).scalar_one_or_none()
        if dep is None or latest is None or not latest.output_summary:
            return
        marker = f"[Upstream output: {dep.id}]"
        row = scoped.get(Task, task.id)
        if row is None or (row.description and marker in row.description):
            return
        row.description = (
            (row.description or "")
            + f"\n\n{marker} from {latest.agent_role} task '{dep.title}':\n"
            + latest.output_summary[:UPSTREAM_CONTEXT_CHARS]
        )
        session.commit()
        task.description = row.description


def handle_post_run(
    session: Session, settings: Settings, *, task: Task, agent_role: str, run: AgentRun
) -> tuple[list[UUID], UUID | None]:
    """Route completed work through the Portfolio Manager."""
    if agent_role == "research" and run.status == "completed" and run.output_summary:
        pm_task = create_portfolio_evaluation_task(
            session, settings, research_task=task, research_output=run.output_summary
        )
        return ([pm_task.id] if pm_task else []), None

    if agent_role == "growth" and run.status == "completed" and run.output_summary:
        proposals = extract_growth_proposals(run.output_summary)
        if proposals is None or not proposals.proposals:
            with business_scope(session, task.business_id) as scoped:
                _audit(
                    scoped,
                    business_id=task.business_id,
                    event_type="orchestrator.growth_no_proposals",
                    target_type="task",
                    target_id=str(task.id),
                    details={"parsed": proposals is not None},
                )
                session.commit()
            return [], None
        rendered = render_proposals_for_pm(proposals)
        pm_task = create_portfolio_evaluation_task(
            session,
            settings,
            research_task=task,
            research_output=rendered,
            title=f"Evaluate & assign: growth proposals ({len(proposals.proposals)}) — {task.title}",
            description=(
                "The Growth Agent reviewed this business's actual performance and proposes the "
                "improvements below. Check each against the finance_report in your context. "
                "Assign only the worthwhile ones (product v2 / bundle builds, marketing, or follow-up "
                "research) using a task_assignments block, or reject them all.\n\n"
                f"{rendered[:UPSTREAM_CONTEXT_CHARS]}"
            ),
            attempted="growth_proposal_evaluation",
        )
        return ([pm_task.id] if pm_task else []), None

    if agent_role == "portfolio_manager" and run.status in ("completed", "awaiting_approval"):
        decision = extract_assignment_decision(
            run.output_summary, max_assignments=settings.max_assignments_per_decision
        )
        if decision is not None:
            return apply_assignment_decision(
                session, settings, pm_task=task, decision=decision, pm_run_status=run.status
            )
    return [], None


# ---------------------------------------------------------------------------
# One orchestrator tick (used by the background worker and the API)
# ---------------------------------------------------------------------------


def run_orchestrator_tick(
    session: Session,
    settings: Settings,
    *,
    owner: Owner,
    model_client: AgentModelClient | None = None,
    image_client: ImageClient | None = None,
    business_id: UUID | None = None,
    now: datetime | None = None,
) -> TickResult:
    try:
        emergency_stop.assert_can_claim_task(session, settings)
    except (EmergencyStopActiveError, CapabilityDisabledError) as exc:
        return TickResult(status="blocked", message=str(exc))

    recovered = recover_stuck_tasks(
        session, settings, owner=owner, business_id=business_id, now=now
    )
    cancelled = cancel_blocked_dependants(session, owner=owner, business_id=business_id)

    is_pg = session.get_bind().dialect.name == "postgresql"
    task, blocked = _claim_next_runnable(
        session, settings, owner=owner, business_id=business_id, is_pg=is_pg
    )
    if task is None:
        session.rollback()
        if blocked is not None:
            return TickResult(
                status="spend_cap_reached",
                message=(
                    "Runnable tasks are waiting because their business's monthly AI budget "
                    f"is used up ({', '.join(blocked.blocked_business_names)}). "
                    f"'{blocked.business_name}' has ${blocked.monthly_remaining_usd} of "
                    f"${blocked.monthly_budget_usd} left this month but its next task "
                    f"needs up to ${blocked.cost_limit_usd}."
                ),
                business_id=blocked.business_id,
                task_id=blocked.task_id,
                agent_role=blocked.agent_role,
                cancelled_task_ids=cancelled,
                recovered_task_ids=recovered,
            )
        idle_msg = (
            f"Recovered {len(recovered)} stuck task(s); no runnable tasks."
            if recovered
            else "No runnable tasks."
        )
        return TickResult(
            status="idle",
            message=idle_msg,
            cancelled_task_ids=cancelled,
            recovered_task_ids=recovered,
        )

    biz_id, task_id = task.business_id, task.id
    role = resolve_task_role(task)
    if role is None:
        with business_scope(session, biz_id) as scoped:
            row = scoped.get(Task, task_id)
            assert row is not None
            row.status = "failed"
            row.updated_at = datetime.now(timezone.utc)
            _audit(
                scoped,
                business_id=biz_id,
                event_type="task.failed_no_agent_role",
                target_type="task",
                target_id=str(task_id),
                details={"task_type": row.task_type, "assigned_agent": row.assigned_agent},
            )
            session.commit()
        return TickResult(
            status="error",
            message=f"Task has no runnable agent role (task_type '{task.task_type}').",
            business_id=biz_id,
            task_id=task_id,
            cancelled_task_ids=cancelled,
            recovered_task_ids=recovered,
        )

    cost_limit = task_cost_limit(task, settings)
    spend = get_spend_status(session, settings, owner=owner)
    in_flight = sum(get_in_flight_reservations(session, settings, owner=owner).values(), Decimal("0"))
    if not spend.can_afford(cost_limit + in_flight):
        session.rollback()
        return TickResult(
            status="spend_cap_reached",
            message=(
                f"Next task needs up to ${cost_limit} but remaining estimated AI budget is "
                f"${spend.daily_remaining_usd} today / ${spend.monthly_remaining_usd} this month"
                + (f", with up to ${in_flight} reserved by tasks already running." if in_flight else ".")
            ),
            business_id=biz_id,
            task_id=task_id,
            agent_role=role,
            cancelled_task_ids=cancelled,
            recovered_task_ids=recovered,
        )

    now_claim = datetime.now(timezone.utc)
    with business_scope(session, biz_id) as scoped:
        row = scoped.get(Task, task_id)
        assert row is not None
        row.status = "claimed"
        row.updated_at = now_claim
        _audit(
            scoped,
            business_id=biz_id,
            event_type="task.claimed",
            target_type="task",
            target_id=str(task_id),
            details={"role": role, "priority": row.priority, "workflow_depth": row.workflow_depth},
            actor_id="worker",
        )
        session.commit()

    _attach_upstream_context(session, task)

    try:
        client = model_client or build_model_client(settings)
        model_name = resolve_model_for_provider(settings, role)  # type: ignore[arg-type]
        run = execute_task(
            session,
            settings,
            business_id=biz_id,
            task_id=task_id,
            agent_role=role,  # type: ignore[arg-type]
            model_client=client,
            model_override=model_name,
            image_client=image_client,
        )
    except (ModelConfigurationError, TaskNotClaimableError, EmergencyStopActiveError, CapabilityDisabledError) as exc:
        session.rollback()
        with business_scope(session, biz_id) as scoped:
            row = scoped.get(Task, task_id)
            if row is not None and row.status == "claimed":
                row.status = "queued"
                row.updated_at = datetime.now(timezone.utc)
                session.commit()
        return TickResult(
            status="blocked",
            message=str(exc),
            business_id=biz_id,
            task_id=task_id,
            agent_role=role,
            cancelled_task_ids=cancelled,
            recovered_task_ids=recovered,
        )

    with business_scope(session, biz_id) as scoped:
        fresh_task = scoped.get(Task, task_id)
    assert fresh_task is not None
    created_ids, approval_id = handle_post_run(
        session, settings, task=fresh_task, agent_role=role, run=run
    )
    return TickResult(
        status="ran",
        message=f"Ran {role} task '{fresh_task.title}' -> {run.status}.",
        business_id=biz_id,
        task_id=task_id,
        agent_role=role,
        run_id=run.id,
        run_status=run.status,
        created_task_ids=created_ids,
        cancelled_task_ids=cancelled,
        recovered_task_ids=recovered,
        approval_id=approval_id,
    )


# ---------------------------------------------------------------------------
# Approval Inbox resume hook
# ---------------------------------------------------------------------------


def on_approval_decided(
    session: Session, *, approval: Approval, decision: str, owner: Owner
) -> list[UUID]:
    """Resume (approved) or cancel (rejected) the task waiting on this approval.

    Returns the ids of tasks whose state changed.
    """
    if approval.task_id is None:
        return []
    changed: list[UUID] = []
    now = datetime.now(timezone.utc)
    with business_scope(session, approval.business_id) as scoped:
        task = scoped.get(Task, approval.task_id)
        if task is None or task.status != "awaiting_approval":
            return []
        still_pending = session.execute(
            select(func.count())
            .select_from(Approval)
            .where(
                Approval.business_id == approval.business_id,
                Approval.task_id == task.id,
                Approval.status == "pending",
                Approval.id != approval.id,
            )
        ).scalar_one()
        if decision == "approved":
            if still_pending:
                return []
            task.status = "completed"
            event = "task.resumed_after_approval"
        else:
            task.status = "cancelled"
            event = "task.cancelled_after_rejection"
        task.updated_at = now
        _audit(
            scoped,
            business_id=approval.business_id,
            event_type=event,
            target_type="task",
            target_id=str(task.id),
            details={"approval_id": str(approval.id), "action_type": approval.action_type},
            actor_type="owner",
            actor_id=owner.user_id,
        )
        session.commit()
        changed.append(task.id)
    if decision != "approved":
        changed.extend(
            cancel_blocked_dependants(session, owner=owner, business_id=approval.business_id)
        )
    return changed
