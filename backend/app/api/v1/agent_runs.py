"""Owner-only Agent Runs read endpoints (per-business and portfolio-wide)."""

from datetime import datetime
from decimal import Decimal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import get_db
from app.auth.owner import Owner, require_owner
from app.auth.permissions import BusinessContext, require_business_access
from app.db.models import AgentRun
from app.db.scope import business_scope, owner_portfolio_scope

router = APIRouter(tags=["agent-runs"])


class AgentRunResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    business_id: UUID
    task_id: UUID
    agent_role: str
    provider: str
    model: str
    status: str
    turns_used: int
    total_input_tokens: int
    total_output_tokens: int
    total_estimated_cost_usd: Decimal
    output_summary: str | None
    error_message: str | None
    trace_id: str | None
    started_at: datetime
    finished_at: datetime | None


@router.get("/businesses/{business_id}/agent-runs", response_model=list[AgentRunResponse])
def list_business_agent_runs(
    task_id: UUID | None = Query(default=None),
    status_filter: str | None = Query(default=None, alias="status"),
    ctx: BusinessContext = Depends(require_business_access),
    db: Session = Depends(get_db),
) -> list[AgentRunResponse]:
    with business_scope(db, ctx.business_id) as scoped:
        stmt = scoped.select(AgentRun).order_by(AgentRun.started_at.desc())
        if task_id is not None:
            stmt = stmt.where(AgentRun.task_id == task_id)
        if status_filter is not None:
            stmt = stmt.where(AgentRun.status == status_filter)
        rows = list(db.execute(stmt).scalars().all())
    return [AgentRunResponse.model_validate(r) for r in rows]


@router.get(
    "/businesses/{business_id}/agent-runs/{run_id}",
    response_model=AgentRunResponse,
)
def get_business_agent_run(
    run_id: UUID,
    ctx: BusinessContext = Depends(require_business_access),
    db: Session = Depends(get_db),
) -> AgentRunResponse:
    with business_scope(db, ctx.business_id) as scoped:
        row = scoped.get(AgentRun, run_id)
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Agent run not found."
        )
    return AgentRunResponse.model_validate(row)


@router.get("/portfolio/agent-runs", response_model=list[AgentRunResponse])
def list_portfolio_agent_runs(
    business_id: UUID | None = Query(default=None),
    status_filter: str | None = Query(default=None, alias="status"),
    owner: Owner = Depends(require_owner),
    db: Session = Depends(get_db),
) -> list[AgentRunResponse]:
    with owner_portfolio_scope(db, owner=owner):
        stmt = select(AgentRun).order_by(AgentRun.started_at.desc())
        if business_id is not None:
            stmt = stmt.where(AgentRun.business_id == business_id)
        if status_filter is not None:
            stmt = stmt.where(AgentRun.status == status_filter)
        rows = list(db.execute(stmt).scalars().all())
    return [AgentRunResponse.model_validate(r) for r in rows]
