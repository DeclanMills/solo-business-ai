"""Business-scoped permission and lifecycle-state guards."""

from dataclasses import dataclass
from uuid import UUID

from fastapi import Depends, HTTPException, status
from sqlalchemy.orm import Session

from app.api.deps import get_db
from app.auth.owner import Owner, require_owner
from app.db.models import Business
from app.services import businesses as business_service
from app.services.businesses import BusinessNotFoundError


@dataclass(frozen=True)
class BusinessContext:
    owner: Owner
    business: Business

    @property
    def business_id(self) -> UUID:
        return self.business.id


def require_business_access(
    business_id: UUID,
    owner: Owner = Depends(require_owner),
    db: Session = Depends(get_db),
) -> BusinessContext:
    """Verify the owner is authorised and the target business exists."""
    try:
        biz = business_service.get_business(db, owner=owner, business_id=business_id)
    except BusinessNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Business not found."
        ) from None
    return BusinessContext(owner=owner, business=biz)


def require_not_archived(ctx: BusinessContext = Depends(require_business_access)) -> BusinessContext:
    """Block mutations on archived businesses (archived records are read-only)."""
    if ctx.business.status == "archived":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Business '{ctx.business.slug}' is archived and read-only.",
        )
    return ctx


def require_operational_business(
    ctx: BusinessContext = Depends(require_not_archived),
) -> BusinessContext:
    """Block operational actions (tasks, approvals) while a business is paused."""
    if ctx.business.status == "paused":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Business '{ctx.business.slug}' is paused; resume it before running operational actions.",
        )
    return ctx
