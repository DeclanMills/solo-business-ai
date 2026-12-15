"""Business-scoped Task endpoints (creating tasks is blocked while paused)."""

from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy.orm import Session

from app.api.deps import get_db
from app.auth.permissions import (
    BusinessContext,
    require_business_access,
    require_not_archived,
    require_operational_business,
)
from app.services import operations as ops
from app.services.operations import ResourceNotFoundError

router = APIRouter(prefix="/businesses/{business_id}/tasks", tags=["tasks"])

TaskStatus = Literal[
    "queued",
    "claimed",
    "running",
    "awaiting_approval",
    "completed",
    "failed",
    "cancelled",
]
TaskTitle = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=2, max_length=200)
]
TaskType = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=2, max_length=64)
]
PositiveMoney = Annotated[
    Decimal, Field(gt=Decimal("0.00"), max_digits=14, decimal_places=2)
]


class TaskCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: TaskTitle
    task_type: TaskType
    description: str | None = Field(default=None, max_length=4000)
    product_id: UUID | None = None
    assigned_agent: str | None = Field(default=None, max_length=64)
    cost_limit_usd: PositiveMoney | None = None
    max_turns: int = Field(default=10, ge=1, le=100)
    timeout_seconds: int = Field(default=300, ge=10, le=3600)
    retry_limit: int = Field(default=2, ge=0, le=10)
    priority: int = Field(default=50, ge=0, le=100)
    depends_on_task_id: UUID | None = None


class TaskUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: TaskTitle | None = None
    description: str | None = Field(default=None, max_length=4000)
    status: Literal["queued", "cancelled"] | None = None
    assigned_agent: str | None = Field(default=None, max_length=64)
    cost_limit_usd: PositiveMoney | None = None
    max_turns: int | None = Field(default=None, ge=1, le=100)
    timeout_seconds: int | None = Field(default=None, ge=10, le=3600)
    retry_limit: int | None = Field(default=None, ge=0, le=10)
    priority: int | None = Field(default=None, ge=0, le=100)


class TaskResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    business_id: UUID
    product_id: UUID | None
    title: str
    description: str | None
    task_type: str
    status: str
    assigned_agent: str | None
    cost_limit_usd: Decimal | None
    max_turns: int
    timeout_seconds: int
    retry_limit: int
    retry_count: int
    parent_task_id: UUID | None
    depends_on_task_id: UUID | None
    priority: int
    workflow_depth: int
    created_at: datetime
    updated_at: datetime


@router.post("", response_model=TaskResponse, status_code=status.HTTP_201_CREATED)
def create_task(
    body: TaskCreate,
    ctx: BusinessContext = Depends(require_operational_business),
    db: Session = Depends(get_db),
) -> TaskResponse:
    try:
        task = ops.create_task(
            db,
            business_id=ctx.business_id,
            owner=ctx.owner,
            title=body.title,
            task_type=body.task_type,
            description=body.description,
            product_id=body.product_id,
            assigned_agent=body.assigned_agent,
            cost_limit_usd=body.cost_limit_usd,
            max_turns=body.max_turns,
            timeout_seconds=body.timeout_seconds,
            retry_limit=body.retry_limit,
            priority=body.priority,
            depends_on_task_id=body.depends_on_task_id,
        )
    except ResourceNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from None
    return TaskResponse.model_validate(task)


@router.get("", response_model=list[TaskResponse])
def list_tasks(
    status_filter: TaskStatus | None = Query(default=None, alias="status"),
    ctx: BusinessContext = Depends(require_business_access),
    db: Session = Depends(get_db),
) -> list[TaskResponse]:
    rows = ops.list_tasks(db, business_id=ctx.business_id, status=status_filter)
    return [TaskResponse.model_validate(r) for r in rows]


@router.get("/{task_id}", response_model=TaskResponse)
def get_task(
    task_id: UUID,
    ctx: BusinessContext = Depends(require_business_access),
    db: Session = Depends(get_db),
) -> TaskResponse:
    try:
        task = ops.get_task(db, business_id=ctx.business_id, task_id=task_id)
    except ResourceNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Task not found."
        ) from None
    return TaskResponse.model_validate(task)


@router.patch("/{task_id}", response_model=TaskResponse)
def update_task(
    task_id: UUID,
    body: TaskUpdate,
    ctx: BusinessContext = Depends(require_not_archived),
    db: Session = Depends(get_db),
) -> TaskResponse:
    changes = body.model_dump(exclude_unset=True)
    if not changes:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="At least one field must be provided to update.",
        )
    try:
        task = ops.update_task(
            db,
            business_id=ctx.business_id,
            owner=ctx.owner,
            task_id=task_id,
            changes=changes,
        )
    except ResourceNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Task not found."
        ) from None
    return TaskResponse.model_validate(task)
