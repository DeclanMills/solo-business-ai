"""Owner storefront endpoints: propose/unpublish listings, view orders, retry delivery.

Publishing and unpublishing always go through the Approval Inbox; these
endpoints only create approval requests or read state.
"""

from datetime import datetime
from decimal import Decimal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.api.deps import get_app_settings, get_db
from app.auth.permissions import BusinessContext, require_business_access, require_not_archived
from app.config import Settings
from app.db.models import Order, StorefrontListing
from app.db.scope import business_scope
from app.storefront.listings import ListingError, ListingSpec, propose_listing, propose_unpublish
from app.storefront.orders import deliver_order

router = APIRouter(tags=["storefront"])


class ProposalResponse(BaseModel):
    approval_id: UUID
    created: bool
    status: str
    summary: str


class ListingResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    business_id: UUID
    product_id: UUID | None
    approval_id: UUID
    slug: str
    title: str
    headline: str | None
    price: Decimal
    currency: str
    deliverable_ids: list[UUID]
    image_deliverable_id: UUID | None
    stripe_product_id: str
    stripe_price_id: str
    status: str
    published_at: datetime
    unpublished_at: datetime | None
    url: str | None = None


class OrderResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    business_id: UUID
    listing_id: UUID
    product_id: UUID | None
    stripe_checkout_session_id: str
    stripe_payment_intent_id: str | None
    customer_email: str | None
    amount_total: Decimal
    amount_refunded: Decimal
    currency: str
    fee_amount: Decimal | None
    fee_currency: str | None
    status: str
    delivery_status: str
    delivery_error: str | None
    delivered_at: datetime | None
    paid_at: datetime


class DeliveryResponse(BaseModel):
    status: str
    detail: str | None
    # Only returned when EMAIL_PROVIDER=console (local testing).
    download_url: str | None


class UnpublishRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str | None = Field(default=None, max_length=500)


def _listing(row: StorefrontListing, settings: Settings) -> ListingResponse:
    out = ListingResponse.model_validate(row)
    if settings.public_base_url:
        out.url = f"{settings.public_base_url}/store/{row.slug}"
    return out


@router.post(
    "/businesses/{business_id}/storefront/listings/propose",
    response_model=ProposalResponse,
    status_code=status.HTTP_201_CREATED,
)
def propose(
    body: ListingSpec,
    ctx: BusinessContext = Depends(require_not_archived),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> ProposalResponse:
    try:
        approval, created = propose_listing(
            db, settings, business_id=ctx.business_id, spec=body, requested_by="owner",
            actor_type="owner", actor_id=ctx.owner.user_id,
        )
    except ListingError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    return ProposalResponse(approval_id=approval.id, created=created, status=approval.status,
                            summary=approval.summary)


@router.get("/businesses/{business_id}/storefront/listings", response_model=list[ListingResponse])
def list_listings(
    ctx: BusinessContext = Depends(require_business_access),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> list[ListingResponse]:
    with business_scope(db, ctx.business_id) as scoped:
        rows = db.execute(
            scoped.select(StorefrontListing).order_by(StorefrontListing.published_at.desc())
        ).scalars().all()
    return [_listing(r, settings) for r in rows]


@router.post(
    "/businesses/{business_id}/storefront/listings/{listing_id}/unpublish",
    response_model=ProposalResponse,
    status_code=status.HTTP_201_CREATED,
)
def unpublish(
    listing_id: UUID,
    body: UnpublishRequest | None = None,
    ctx: BusinessContext = Depends(require_business_access),
    db: Session = Depends(get_db),
) -> ProposalResponse:
    try:
        approval, created = propose_unpublish(
            db, business_id=ctx.business_id, listing_id=listing_id, owner_id=ctx.owner.user_id,
            reason=body.reason if body else None,
        )
    except ListingError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    return ProposalResponse(approval_id=approval.id, created=created, status=approval.status,
                            summary=approval.summary)


@router.get("/businesses/{business_id}/storefront/orders", response_model=list[OrderResponse])
def list_orders(
    ctx: BusinessContext = Depends(require_business_access),
    db: Session = Depends(get_db),
) -> list[OrderResponse]:
    with business_scope(db, ctx.business_id) as scoped:
        rows = db.execute(
            scoped.select(Order).order_by(Order.created_at.desc()).limit(500)
        ).scalars().all()
    return [OrderResponse.model_validate(r) for r in rows]


@router.post(
    "/businesses/{business_id}/storefront/orders/{order_id}/deliver",
    response_model=DeliveryResponse,
)
def retry_delivery(
    order_id: UUID,
    ctx: BusinessContext = Depends(require_business_access),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> DeliveryResponse:
    """(Re)send the buyer a fresh download link. Older links are revoked."""
    try:
        result = deliver_order(db, settings, business_id=ctx.business_id, order_id=order_id,
                               actor_type="owner", actor_id=ctx.owner.user_id)
    except LookupError:
        raise HTTPException(status_code=404, detail="Order not found.") from None
    return DeliveryResponse(status=result.status, detail=result.detail, download_url=result.download_url)
