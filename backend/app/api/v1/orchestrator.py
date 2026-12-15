"""Owner-only orchestration endpoints (Milestone 8).

* ``GET  /orchestrator/status``  — spend caps (portfolio + per-business monthly
  budgets), standing permission, runnable queue.
* ``POST /orchestrator/tick``    — run ONE orchestrator step synchronously (same
  code path as the background worker; useful when the worker is not running).
* ``GET  /businesses/{id}/memory`` — business-scoped persistent agent memory.
* ``GET  /agents/overview``      — every agent in rank order with live state,
  queue, success rate, latency, tokens and estimated cost (read-only).
"""

from datetime import datetime
from decimal import Decimal
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, ConfigDict
from sqlalchemy.orm import Session

from app.agents.memory import list_memory
from app.agents.orchestrator import (
    get_business_budget_statuses,
    get_spend_status,
    list_runnable_tasks,
    resolve_task_role,
    run_orchestrator_tick,
)
from app.api.deps import get_app_settings, get_db
from app.auth.owner import Owner, require_owner
from app.auth.permissions import BusinessContext, require_business_access
from app.config import Settings
from app.services.agent_monitor import build_agent_overview

router = APIRouter(tags=["orchestrator"])


class TickRequest(BaseModel):
    business_id: UUID | None = None


class TickResponse(BaseModel):
    status: str
    message: str
    business_id: UUID | None
    task_id: UUID | None
    agent_role: str | None
    run_id: UUID | None
    run_status: str | None
    created_task_ids: list[UUID]
    cancelled_task_ids: list[UUID]
    recovered_task_ids: list[UUID] = []
    approval_id: UUID | None


class RunnableTask(BaseModel):
    id: UUID
    business_id: UUID
    title: str
    agent_role: str | None
    priority: int
    workflow_depth: int
    depends_on_task_id: UUID | None


class BusinessBudget(BaseModel):
    """Estimated AI usage this month vs. the business's own monthly AI budget."""

    business_id: UUID
    business_name: str
    business_status: str
    monthly_budget_usd: Decimal | None
    spent_month_usd: Decimal
    monthly_remaining_usd: Decimal | None
    budget_reached: bool


class OrchestratorStatus(BaseModel):
    agent_provider: str
    agent_execution_enabled: bool
    standing_auto_handover_enabled: bool
    spent_today_usd: Decimal
    spent_month_usd: Decimal
    daily_limit_usd: Decimal
    monthly_limit_usd: Decimal
    daily_remaining_usd: Decimal
    monthly_remaining_usd: Decimal
    max_workflow_depth: int
    max_agent_tasks_per_business_per_day: int
    worker_poll_interval_seconds: int
    business_budgets: list[BusinessBudget]
    runnable_tasks: list[RunnableTask]


class MemoryEntryResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    business_id: UUID
    source_task_id: UUID | None
    source_agent_role: str
    category: str
    title: str
    content: str
    created_at: datetime


@router.get("/orchestrator/status", response_model=OrchestratorStatus)
def orchestrator_status(
    owner: Owner = Depends(require_owner),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> OrchestratorStatus:
    spend = get_spend_status(db, settings, owner=owner)
    budgets = get_business_budget_statuses(db, owner=owner)
    runnable = list_runnable_tasks(db, owner=owner, limit=25)
    return OrchestratorStatus(
        agent_provider=settings.agent_provider,
        agent_execution_enabled=settings.agent_execution_enabled,
        standing_auto_handover_enabled=settings.standing_auto_handover_enabled,
        spent_today_usd=spend.spent_today_usd,
        spent_month_usd=spend.spent_month_usd,
        daily_limit_usd=spend.daily_limit_usd,
        monthly_limit_usd=spend.monthly_limit_usd,
        daily_remaining_usd=spend.daily_remaining_usd,
        monthly_remaining_usd=spend.monthly_remaining_usd,
        max_workflow_depth=settings.max_workflow_depth,
        max_agent_tasks_per_business_per_day=settings.max_agent_tasks_per_business_per_day,
        worker_poll_interval_seconds=settings.worker_poll_interval_seconds,
        business_budgets=[
            BusinessBudget(
                business_id=b.business_id,
                business_name=b.business_name,
                business_status=b.business_status,
                monthly_budget_usd=b.monthly_budget_usd,
                spent_month_usd=b.spent_month_usd,
                monthly_remaining_usd=b.monthly_remaining_usd,
                budget_reached=b.budget_reached,
            )
            for b in budgets.values()
        ],
        runnable_tasks=[
            RunnableTask(
                id=t.id,
                business_id=t.business_id,
                title=t.title,
                agent_role=resolve_task_role(t),
                priority=t.priority,
                workflow_depth=t.workflow_depth,
                depends_on_task_id=t.depends_on_task_id,
            )
            for t in runnable
        ],
    )


@router.post("/orchestrator/tick", response_model=TickResponse)
def orchestrator_tick(
    body: TickRequest | None = None,
    owner: Owner = Depends(require_owner),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> TickResponse:
    result = run_orchestrator_tick(
        db,
        settings,
        owner=owner,
        business_id=body.business_id if body is not None else None,
    )
    return TickResponse(**result.__dict__)


@router.get("/businesses/{business_id}/memory", response_model=list[MemoryEntryResponse])
def business_memory(
    limit: int = Query(default=50, ge=1, le=200),
    ctx: BusinessContext = Depends(require_business_access),
    db: Session = Depends(get_db),
) -> list[MemoryEntryResponse]:
    rows = list_memory(db, business_id=ctx.business_id, limit=limit)
    return [MemoryEntryResponse.model_validate(r) for r in rows]


@router.get("/agents/overview")
def agents_overview(
    owner: Owner = Depends(require_owner),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> dict:
    """Owner-level agent monitoring snapshot, ordered by rank (Portfolio Manager first)."""
    return build_agent_overview(db, settings, owner=owner)
