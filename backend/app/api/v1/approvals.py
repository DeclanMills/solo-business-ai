"""Approval inbox and governance endpoints (approve, reject, idempotent execute)."""

from datetime import datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy.orm import Session

from app.agents.orchestrator import on_approval_decided
from app.api.deps import get_app_settings, get_db
from app.auth.owner import Owner, require_owner
from app.auth.permissions import (
    BusinessContext,
    require_business_access,
    require_operational_business,
)
from app.config import Settings
from app.services import approvals as approval_service
from app.services.approvals import (
    ApprovalExecutionBlockedError,
    ApprovalExecutionFailedError,
    ApprovalNotFoundError,
    ApprovalStateError,
)

router = APIRouter(tags=["approvals"])

ApprovalStatus = Literal["pending", "approved", "rejected", "expired"]
Reason = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)
]
ActionType = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=2, max_length=100)
]
IdempotencyKey = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)
]


class ApprovalCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action_type: ActionType
    summary: Annotated[str, StringConstraints(strip_whitespace=True, min_length=5, max_length=2000)]
    payload: dict[str, Any] = Field(default_factory=dict)
    task_id: UUID | None = None
    requested_by: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=2, max_length=255)
    ] = "owner"
    idempotency_key: IdempotencyKey | None = None


class ApprovalDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: Reason


class ApprovalResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    business_id: UUID
    task_id: UUID | None
    action_type: str
    summary: str
    payload: dict[str, Any]
    status: str
    requested_by: str
    decided_by: str | None
    decision_reason: str | None
    decided_at: datetime | None
    idempotency_key: str | None
    execution_status: str
    executed_at: datetime | None
    execution_result: dict[str, Any] | None
    created_at: datetime


class ApprovalExecutionResponse(BaseModel):
    approval: ApprovalResponse
    already_executed: bool


@router.get("/approvals", response_model=list[ApprovalResponse])
def list_approval_inbox(
    status_filter: ApprovalStatus | None = Query(default=None, alias="status"),
    business_id: UUID | None = Query(default=None),
    owner: Owner = Depends(require_owner),
    db: Session = Depends(get_db),
) -> list[ApprovalResponse]:
    rows = approval_service.list_approvals(
        db, owner=owner, status=status_filter, business_id=business_id
    )
    return [ApprovalResponse.model_validate(r) for r in rows]


@router.post(
    "/businesses/{business_id}/approvals",
    response_model=ApprovalResponse,
    status_code=status.HTTP_201_CREATED,
)
def request_approval(
    body: ApprovalCreate,
    response: Response,
    ctx: BusinessContext = Depends(require_operational_business),
    db: Session = Depends(get_db),
) -> ApprovalResponse:
    try:
        approval, created = approval_service.request_approval(
            db,
            business_id=ctx.business_id,
            owner=ctx.owner,
            action_type=body.action_type,
            summary=body.summary,
            payload=body.payload,
            requested_by=body.requested_by,
            task_id=body.task_id,
            idempotency_key=body.idempotency_key,
        )
    except ApprovalNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from None
    if not created:
        response.status_code = status.HTTP_200_OK
    return ApprovalResponse.model_validate(approval)


@router.get(
    "/businesses/{business_id}/approvals/{approval_id}",
    response_model=ApprovalResponse,
)
def get_business_approval(
    approval_id: UUID,
    ctx: BusinessContext = Depends(require_business_access),
    db: Session = Depends(get_db),
) -> ApprovalResponse:
    try:
        approval = approval_service.get_approval(
            db, business_id=ctx.business_id, approval_id=approval_id
        )
    except ApprovalNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Approval not found."
        ) from None
    return ApprovalResponse.model_validate(approval)


@router.post("/approvals/{approval_id}/approve", response_model=ApprovalResponse)
def approve_request(
    approval_id: UUID,
    body: ApprovalDecision,
    owner: Owner = Depends(require_owner),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> ApprovalResponse:
    try:
        approval = approval_service.approve_approval(
            db, owner=owner, approval_id=approval_id, reason=body.reason
        )
    except ApprovalNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Approval not found."
        ) from None
    except ApprovalStateError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from None
    _sync_deliverable_status(db, business_id=approval.business_id, approval_id=approval.id, new_status="approved")
    # Milestone 8: resume the waiting task so the worker can run downstream tasks.
    on_approval_decided(db, approval=approval, decision="approved", owner=owner)
    _after_approval(db, settings, approval=approval, owner=owner)
    return ApprovalResponse.model_validate(_reload(db, owner, approval.id))


def _reload(db: Session, owner: Owner, approval_id: UUID):
    from sqlalchemy import select

    from app.db.models import Approval
    from app.db.scope import owner_portfolio_scope

    with owner_portfolio_scope(db, owner=owner):
        row = db.execute(select(Approval).where(Approval.id == approval_id)).scalar_one()
        db.refresh(row)
        return row


def _after_approval(db: Session, settings: Settings, *, approval, owner: Owner) -> None:
    """Milestone 10 hands-off steps after an approval (never fail the approve call).

    * Approved marketing assets -> the platform proposes the storefront listing.
    * Approved publish/unpublish -> executed immediately (all gates still apply;
      if blocked or failed, the approval shows it and can be executed later).
    """
    import logging

    from app.storefront.listings import (
        AUTO_EXECUTE_ACTIONS,
        propose_listing_from_marketing_review,
    )

    log = logging.getLogger("solo.approvals")
    try:
        propose_listing_from_marketing_review(db, settings, approval=approval)
    except Exception:  # noqa: BLE001
        db.rollback()
        log.exception("Could not propose a storefront listing for approval %s", approval.id)
    from app.websites.service import WEBSITE_EXECUTORS

    auto = AUTO_EXECUTE_ACTIONS | frozenset(WEBSITE_EXECUTORS)
    if approval.action_type in auto and settings.external_actions_enabled:
        try:
            approval_service.execute_approval(
                db, owner=owner, approval_id=approval.id, settings=settings
            )
        except (ApprovalExecutionBlockedError, ApprovalExecutionFailedError, ApprovalStateError):
            pass


@router.post("/approvals/{approval_id}/reject", response_model=ApprovalResponse)
def reject_request(
    approval_id: UUID,
    body: ApprovalDecision,
    owner: Owner = Depends(require_owner),
    db: Session = Depends(get_db),
) -> ApprovalResponse:
    try:
        approval = approval_service.reject_approval(
            db, owner=owner, approval_id=approval_id, reason=body.reason
        )
    except ApprovalNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Approval not found."
        ) from None
    except ApprovalStateError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from None
    _sync_deliverable_status(db, business_id=approval.business_id, approval_id=approval.id, new_status="rejected")
    # Milestone 11: a rejected website version returns to draft (the live site
    # is untouched); a rejected domain is marked rejected.
    from app.websites.service import on_rejected as website_on_rejected

    website_on_rejected(db, approval)
    on_approval_decided(db, approval=approval, decision="rejected", owner=owner)
    return ApprovalResponse.model_validate(approval)


def _sync_deliverable_status(db: Session, *, business_id: UUID, approval_id: UUID, new_status: str) -> None:
    from app.db.models import Deliverable
    from app.db.scope import business_scope

    with business_scope(db, business_id) as scoped:
        rows = list(
            db.execute(scoped.select(Deliverable).where(Deliverable.approval_id == approval_id))
            .scalars()
            .all()
        )
        for row in rows:
            row.approval_status = new_status
        if rows:
            db.commit()


@router.post("/approvals/{approval_id}/execute", response_model=ApprovalExecutionResponse)
def execute_approved_request(
    approval_id: UUID,
    owner: Owner = Depends(require_owner),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> ApprovalExecutionResponse:
    try:
        outcome = approval_service.execute_approval(
            db, owner=owner, approval_id=approval_id, settings=settings
        )
    except ApprovalNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Approval not found."
        ) from None
    except ApprovalStateError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from None
    except ApprovalExecutionBlockedError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from None
    except ApprovalExecutionFailedError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Execution failed and can be retried safely: {exc}",
        ) from None
    return ApprovalExecutionResponse(
        approval=ApprovalResponse.model_validate(outcome.approval),
        already_executed=outcome.already_executed,
    )
