"""Owner-only business management endpoints.

Businesses can be created, listed, viewed, updated and archived, but never
hard-deleted, so audit logs and financial history are always preserved.
"""

from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy.orm import Session

from app.api.deps import get_db
from app.auth.owner import Owner, require_owner
from app.db.models import Business
from app.services import businesses as business_service
from app.services.businesses import (
    BusinessArchivedError,
    BusinessNotFoundError,
    DuplicateBusinessSlugError,
)

router = APIRouter(prefix="/businesses", tags=["businesses"])

BusinessStatus = Literal["draft", "active", "paused", "archived"]
BusinessName = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=2, max_length=120)
]
BusinessSlug = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True,
        min_length=2,
        max_length=80,
        pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$",
    ),
]
CurrencyCode = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=3, max_length=3, pattern=r"^[A-Za-z]{3}$")
]
MoneyAmount = Annotated[
    Decimal, Field(ge=Decimal("0.00"), max_digits=14, decimal_places=2)
]


Reason = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=10, max_length=1000)
]


class BusinessLifecycleChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: Reason


class BusinessCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: BusinessName
    slug: BusinessSlug
    description: str | None = Field(default=None, max_length=2000)
    status: BusinessStatus = "draft"
    currency: CurrencyCode = "GBP"
    monthly_budget_usd: MoneyAmount | None = None


class BusinessUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: BusinessName | None = None
    description: str | None = Field(default=None, max_length=2000)
    status: BusinessStatus | None = None
    currency: CurrencyCode | None = None
    monthly_budget_usd: MoneyAmount | None = None


class BusinessResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str
    slug: str
    description: str | None
    status: str
    currency: str
    monthly_budget_usd: Decimal | None
    created_at: datetime
    updated_at: datetime


def _to_response(biz: Business) -> BusinessResponse:
    return BusinessResponse.model_validate(biz)


@router.post("", response_model=BusinessResponse, status_code=status.HTTP_201_CREATED)
def create_business(
    body: BusinessCreate,
    owner: Owner = Depends(require_owner),
    db: Session = Depends(get_db),
) -> BusinessResponse:
    try:
        biz = business_service.create_business(
            db,
            owner=owner,
            name=body.name,
            slug=body.slug,
            description=body.description,
            status=body.status,
            currency=body.currency,
            monthly_budget_usd=body.monthly_budget_usd,
        )
    except DuplicateBusinessSlugError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from None
    return _to_response(biz)


@router.get("", response_model=list[BusinessResponse])
def list_businesses(
    status_filter: BusinessStatus | None = Query(default=None, alias="status"),
    owner: Owner = Depends(require_owner),
    db: Session = Depends(get_db),
) -> list[BusinessResponse]:
    rows = business_service.list_businesses(db, owner=owner, status=status_filter)
    return [_to_response(row) for row in rows]


@router.get("/{business_id}", response_model=BusinessResponse)
def get_business(
    business_id: UUID,
    owner: Owner = Depends(require_owner),
    db: Session = Depends(get_db),
) -> BusinessResponse:
    try:
        biz = business_service.get_business(db, owner=owner, business_id=business_id)
    except BusinessNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Business not found."
        ) from None
    return _to_response(biz)


@router.patch("/{business_id}", response_model=BusinessResponse)
def update_business(
    business_id: UUID,
    body: BusinessUpdate,
    owner: Owner = Depends(require_owner),
    db: Session = Depends(get_db),
) -> BusinessResponse:
    changes = body.model_dump(exclude_unset=True)
    if not changes:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="At least one field must be provided to update.",
        )
    try:
        biz = business_service.update_business(
            db, owner=owner, business_id=business_id, changes=changes
        )
    except BusinessNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Business not found."
        ) from None
    return _to_response(biz)


@router.post("/{business_id}/pause", response_model=BusinessResponse)
def pause_business(
    business_id: UUID,
    body: BusinessLifecycleChange,
    owner: Owner = Depends(require_owner),
    db: Session = Depends(get_db),
) -> BusinessResponse:
    try:
        biz = business_service.pause_business(
            db, owner=owner, business_id=business_id, reason=body.reason
        )
    except BusinessNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Business not found."
        ) from None
    except BusinessArchivedError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from None
    return _to_response(biz)


@router.post("/{business_id}/resume", response_model=BusinessResponse)
def resume_business(
    business_id: UUID,
    body: BusinessLifecycleChange,
    owner: Owner = Depends(require_owner),
    db: Session = Depends(get_db),
) -> BusinessResponse:
    try:
        biz = business_service.resume_business(
            db, owner=owner, business_id=business_id, reason=body.reason
        )
    except BusinessNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Business not found."
        ) from None
    except BusinessArchivedError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from None
    return _to_response(biz)
