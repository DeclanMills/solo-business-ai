"""Storefront listings: proposals (always via the Approval Inbox) and the
publish / unpublish executors that run only from an executed approval.

Flow (hands-off):
  Marketing deliverable_review approved
    -> platform proposes ``publish_listing`` (product files + listing copy + image)
    -> owner approves -> executor creates the Stripe product + price
       (idempotency keys derived from the approval id) -> listing goes live.
"""

import hashlib
import json
import re
import uuid
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings
from app.db.models import (
    Approval,
    AuditLog,
    Deliverable,
    ExternalAction,
    Product,
    StorefrontListing,
    StorefrontRoute,
    Task,
)
from app.db.scope import business_scope
from app.integrations.stripe_client import get_stripe, to_minor_units

PUBLISH_ACTION = "publish_listing"
UNPUBLISH_ACTION = "unpublish_listing"
MARKETING_GENERATOR = "marketing_assets"
MAX_PRICE = Decimal("100000")


class ListingError(ValueError):
    pass


class ListingSpec(BaseModel):
    """What gets published. Stored verbatim as the approval payload."""

    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=2, max_length=200)
    headline: str | None = Field(default=None, max_length=300)
    description: str = Field(default="", max_length=8000)
    bullet_points: list[str] = Field(default_factory=list, max_length=12)
    price: Decimal
    currency: str = Field(min_length=3, max_length=3)
    deliverable_ids: list[UUID] = Field(min_length=1, max_length=20)
    image_deliverable_id: UUID | None = None
    product_id: UUID | None = None

    @field_validator("price")
    @classmethod
    def _price(cls, v: Decimal) -> Decimal:
        if not v.is_finite() or v <= 0 or v > MAX_PRICE:
            raise ValueError("price must be between 0.01 and 100000")
        if v != v.quantize(Decimal("0.01")):
            raise ValueError("price may have at most 2 decimal places")
        return v.quantize(Decimal("0.01"))

    @field_validator("currency")
    @classmethod
    def _currency(cls, v: str) -> str:
        v = v.strip().upper()
        if not v.isalpha():
            raise ValueError("currency must be a 3-letter ISO code")
        return v

    @field_validator("bullet_points")
    @classmethod
    def _bullets(cls, v: list[str]) -> list[str]:
        return [b.strip()[:300] for b in v if b and b.strip()]

    def payload(self) -> dict[str, Any]:
        return json.loads(self.model_dump_json())


def _audit(scoped, *, business_id: UUID, event_type: str, target_type: str, target_id: str,
           details: dict, actor_type: str = "system", actor_id: str | None = "platform:storefront") -> None:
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


def _check_files(session: Session, scoped, spec: ListingSpec) -> list[Deliverable]:
    rows: list[Deliverable] = []
    for did in spec.deliverable_ids:
        row = scoped.get(Deliverable, did)
        if row is None:
            raise ListingError(f"Deliverable {did} not found in this business.")
        if row.validation_status != "passed":
            raise ListingError(f"Deliverable '{row.file_name}' failed QA and cannot be sold.")
        if row.approval_status == "rejected":
            raise ListingError(f"Deliverable '{row.file_name}' was rejected.")
        rows.append(row)
    if spec.image_deliverable_id is not None:
        img = scoped.get(Deliverable, spec.image_deliverable_id)
        if img is None or not img.mime_type.startswith("image/"):
            raise ListingError("image_deliverable_id must be an image deliverable in this business.")
    if spec.product_id is not None and scoped.get(Product, spec.product_id) is None:
        raise ListingError("Product not found in this business.")
    return rows


def _create_approval(session: Session, scoped, *, business_id: UUID, task_id: UUID | None,
                     action_type: str, summary: str, payload: dict, requested_by: str,
                     idempotency_key: str, actor_type: str, actor_id: str | None) -> tuple[Approval, bool]:
    existing = session.execute(
        scoped.select(Approval).where(Approval.idempotency_key == idempotency_key)
    ).scalar_one_or_none()
    if existing is not None:
        return existing, False
    now = datetime.now(timezone.utc)
    approval = Approval(
        business_id=business_id,
        task_id=task_id,
        action_type=action_type,
        summary=summary,
        payload=payload,
        status="pending",
        requested_by=requested_by,
        idempotency_key=idempotency_key,
        execution_status="not_executed",
        created_at=now,
    )
    scoped.add(approval)
    session.flush()
    _audit(scoped, business_id=business_id, event_type="approval.requested", target_type="approval",
           target_id=str(approval.id), details={"action_type": action_type, "summary": summary},
           actor_type=actor_type, actor_id=actor_id)
    return approval, True


def _publish_summary(spec: ListingSpec, files: list[Deliverable]) -> str:
    names = ", ".join(f.file_name for f in files)
    return (
        f"PUBLISH to storefront: '{spec.title}' at {spec.price} {spec.currency}. "
        f"Buyers pay via Stripe Checkout and automatically receive: {names}. "
        "Approving creates the Stripe product/price and makes the page live."
    )[:2000]


def propose_listing(session: Session, settings: Settings, *, business_id: UUID, spec: ListingSpec,
                    requested_by: str, actor_type: str = "owner", actor_id: str | None = None,
                    task_id: UUID | None = None, idempotency_key: str | None = None) -> tuple[Approval, bool]:
    """Validate a listing and put it in the Approval Inbox (never publishes directly)."""
    key = idempotency_key or "publish:" + hashlib.sha256(
        f"{business_id}:{spec.model_dump_json()}".encode()
    ).hexdigest()[:40]
    try:
        with business_scope(session, business_id) as scoped:
            files = _check_files(session, scoped, spec)
            approval, created = _create_approval(
                session, scoped, business_id=business_id, task_id=task_id,
                action_type=PUBLISH_ACTION, summary=_publish_summary(spec, files),
                payload=spec.payload(), requested_by=requested_by, idempotency_key=key,
                actor_type=actor_type, actor_id=actor_id,
            )
            session.commit()
    except Exception:
        session.rollback()
        raise
    return approval, created


def propose_unpublish(session: Session, *, business_id: UUID, listing_id: UUID, owner_id: str,
                      reason: str | None = None) -> tuple[Approval, bool]:
    try:
        with business_scope(session, business_id) as scoped:
            listing = scoped.get(StorefrontListing, listing_id)
            if listing is None:
                raise ListingError("Listing not found.")
            if listing.status != "live":
                raise ListingError("Listing is not live.")
            approval, created = _create_approval(
                session, scoped, business_id=business_id, task_id=None,
                action_type=UNPUBLISH_ACTION,
                summary=f"UNPUBLISH '{listing.title}' (stop selling; existing buyers keep access)."
                + (f" Reason: {reason}" if reason else ""),
                payload={"listing_id": str(listing_id)}, requested_by="owner",
                idempotency_key=f"unpublish:{listing_id}:{listing.published_at.isoformat()}",
                actor_type="owner", actor_id=owner_id,
            )
            session.commit()
    except Exception:
        session.rollback()
        raise
    return approval, created


# --- Hands-off: propose a listing when marketing assets are approved -------------

def _lineage_task_ids(session: Session, scoped, task_id: UUID) -> tuple[set[UUID], Task | None]:
    task = scoped.get(Task, task_id)
    if task is None:
        return set(), None
    root = task
    seen: set[UUID] = {task.id}
    while root.parent_task_id is not None and root.parent_task_id not in seen:
        parent = scoped.get(Task, root.parent_task_id)
        if parent is None:
            break
        seen.add(parent.id)
        root = parent
    family: set[UUID] = {root.id}
    frontier = [root.id]
    while frontier:
        children = session.execute(
            scoped.select(Task).where(Task.parent_task_id.in_(frontier))
        ).scalars().all()
        frontier = [c.id for c in children if c.id not in family]
        family.update(frontier)
    return family, root


def propose_listing_from_marketing_review(session: Session, settings: Settings, *,
                                          approval: Approval) -> Approval | None:
    """After the owner approves a marketing assets review, propose the listing.

    Product files = the newest QA-passed, approved, non-marketing deliverables
    produced in the same workflow (task lineage). Returns the new approval, or
    None with an audit row explaining why nothing was proposed.
    """
    if approval.action_type != "deliverable_review" or approval.task_id is None:
        return None
    business_id = approval.business_id
    with business_scope(session, business_id) as scoped:
        reviewed = session.execute(
            scoped.select(Deliverable).where(Deliverable.approval_id == approval.id)
        ).scalars().all()
        listing_doc = next(
            (d for d in reviewed if d.generator_key == MARKETING_GENERATOR and d.variant == "listing"),
            None,
        )
        if listing_doc is None:
            return None
        image = next(
            (d for d in reviewed if d.generator_key == MARKETING_GENERATOR and d.variant == "preview_image"),
            None,
        )
        family, root = _lineage_task_ids(session, scoped, approval.task_id)

        def skip(reason: str) -> None:
            _audit(scoped, business_id=business_id, event_type="storefront.listing_proposal_skipped",
                   target_type="approval", target_id=str(approval.id), details={"reason": reason})
            session.commit()

        candidates = session.execute(
            scoped.select(Deliverable).where(
                Deliverable.originating_task_id.in_(family),
                Deliverable.generator_key != MARKETING_GENERATOR,
                Deliverable.validation_status == "passed",
                Deliverable.approval_status == "approved",
            )
        ).scalars().all() if family else []
        latest: dict[tuple[str, str], Deliverable] = {}
        for d in candidates:
            k = (d.generator_key, d.variant)
            if k not in latest or d.version > latest[k].version:
                latest[k] = d
        files = sorted(latest.values(), key=lambda d: d.file_name)
        if not files:
            skip("No approved, QA-passed product files found in this workflow.")
            return None

        meta = listing_doc.metadata_json or {}
        copy = meta.get("listing") or {}
        product_id = None
        task = scoped.get(Task, approval.task_id)
        for t in (task, root):
            if t is not None and t.product_id is not None:
                product_id = t.product_id
                break
        product = scoped.get(Product, product_id) if product_id else None
        price: Decimal | None = None
        try:
            if meta.get("price"):
                price = Decimal(str(meta["price"]).replace(",", "").strip().lstrip("£$€"))
        except InvalidOperation:
            price = None
        if price is None and product is not None and product.unit_price:
            price = product.unit_price
        currency = (meta.get("currency") or (product.currency if product else None) or "GBP")
        if price is None or price <= 0:
            skip("No price recommended by Marketing and no product unit price set.")
            return None
        title = copy.get("title") or (product.name if product else listing_doc.title)
        description = copy.get("long_description") or copy.get("short_description") or ""
        if copy.get("subheadline"):
            description = f"{copy['subheadline']}\n\n{description}".strip()
        try:
            spec = ListingSpec(
                title=title[:200], headline=(copy.get("headline") or None),
                description=description[:8000], bullet_points=copy.get("bullet_points") or [],
                price=price.quantize(Decimal("0.01")), currency=currency,
                deliverable_ids=[f.id for f in files],
                image_deliverable_id=image.id if image is not None and image.validation_status == "passed" else None,
                product_id=product_id,
            )
        except ValueError as exc:
            skip(f"Listing details invalid: {exc}"[:500])
            return None
    new_approval, _ = propose_listing(
        session, settings, business_id=business_id, spec=spec,
        requested_by="platform:storefront", actor_type="system", actor_id="platform:storefront",
        task_id=None, idempotency_key=f"publish-from-review:{approval.id}",
    )
    return new_approval


# --- Executors (run inside execute_approval after every governance gate) ----------

def _slugify(title: str) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:80]
    return base or "product"


def _log_action(scoped, *, business_id: UUID, approval_id: UUID | None, provider: str,
                operation: str, key: str, external_id: str | None) -> None:
    scoped.add(ExternalAction(
        business_id=business_id, approval_id=approval_id, provider=provider, operation=operation,
        idempotency_key=key, status="succeeded", external_id=external_id,
        created_at=datetime.now(timezone.utc),
    ))


def execute_publish(session: Session, settings: Settings, approval: Approval) -> dict[str, Any]:
    spec = ListingSpec.model_validate(approval.payload)
    business_id = approval.business_id
    with business_scope(session, business_id) as scoped:
        existing = session.execute(
            scoped.select(StorefrontListing).where(StorefrontListing.approval_id == approval.id)
        ).scalar_one_or_none()
        if existing is not None:
            return {"listing_id": str(existing.id), "slug": existing.slug, "already_published": True}
        _check_files(session, scoped, spec)
        slug = f"{_slugify(spec.title)}-{approval.id.hex[:6]}"
        listing_id = uuid.uuid4()
        base = settings.public_base_url or ""
        images = [f"{base}/store/{slug}/image"] if spec.image_deliverable_id and base.startswith("https://") else []
        metadata = {"business_id": str(business_id), "listing_id": str(listing_id),
                    "approval_id": str(approval.id)}
        stripe = get_stripe(settings)
        k_prod = f"publish-{approval.id}-product"
        product = stripe.create_product(name=spec.title, description=spec.headline or spec.description[:500],
                                        metadata=metadata, images=images, idempotency_key=k_prod)
        # The idempotent replay may carry an earlier listing id; trust Stripe's copy.
        listing_id = UUID((product.get("metadata") or {}).get("listing_id") or str(listing_id))
        k_price = f"publish-{approval.id}-price"
        price = stripe.create_price(product_id=product["id"],
                                    unit_amount=to_minor_units(spec.price, spec.currency),
                                    currency=spec.currency, metadata=metadata, idempotency_key=k_price)
        now = datetime.now(timezone.utc)
        listing = StorefrontListing(
            id=listing_id, business_id=business_id, product_id=spec.product_id, approval_id=approval.id,
            slug=slug, title=spec.title, headline=spec.headline, description=spec.description,
            bullet_points=spec.bullet_points, price=spec.price, currency=spec.currency,
            deliverable_ids=[str(d) for d in spec.deliverable_ids],
            image_deliverable_id=spec.image_deliverable_id, stripe_product_id=product["id"],
            stripe_price_id=price["id"], status="live", published_at=now, created_at=now,
        )
        scoped.add(listing)
        session.flush()
        scoped.add(StorefrontRoute(slug=slug, business_id=business_id, listing_id=listing.id))
        _log_action(scoped, business_id=business_id, approval_id=approval.id, provider="stripe",
                    operation="create_product", key=k_prod, external_id=product["id"])
        _log_action(scoped, business_id=business_id, approval_id=approval.id, provider="stripe",
                    operation="create_price", key=k_price, external_id=price["id"])
        if spec.product_id is not None:
            prod = scoped.get(Product, spec.product_id)
            if prod is not None and prod.status in ("idea", "draft", "paused"):
                prod.status = "active"
        _audit(scoped, business_id=business_id, event_type="storefront.listing_published",
               target_type="storefront_listing", target_id=str(listing.id),
               details={"slug": slug, "price": str(spec.price), "currency": spec.currency,
                        "stripe_product_id": product["id"], "stripe_price_id": price["id"],
                        "livemode": bool(price.get("livemode"))})
    return {
        "listing_id": str(listing.id),
        "slug": slug,
        "url": f"{base}/store/{slug}",
        "stripe_product_id": product["id"],
        "stripe_price_id": price["id"],
        "livemode": bool(price.get("livemode")),
    }


def execute_unpublish(session: Session, settings: Settings, approval: Approval) -> dict[str, Any]:
    listing_id = UUID(str(approval.payload.get("listing_id")))
    with business_scope(session, approval.business_id) as scoped:
        listing = scoped.get(StorefrontListing, listing_id)
        if listing is None:
            raise ListingError("Listing not found.")
        if listing.status == "unpublished":
            return {"listing_id": str(listing.id), "already_unpublished": True}
        stripe = get_stripe(settings)
        k_price = f"unpublish-{approval.id}-price"
        k_prod = f"unpublish-{approval.id}-product"
        stripe.archive_price(listing.stripe_price_id, idempotency_key=k_price)
        stripe.archive_product(listing.stripe_product_id, idempotency_key=k_prod)
        listing.status = "unpublished"
        listing.unpublished_at = datetime.now(timezone.utc)
        _log_action(scoped, business_id=listing.business_id, approval_id=approval.id, provider="stripe",
                    operation="archive_price", key=k_price, external_id=listing.stripe_price_id)
        _log_action(scoped, business_id=listing.business_id, approval_id=approval.id, provider="stripe",
                    operation="archive_product", key=k_prod, external_id=listing.stripe_product_id)
        _audit(scoped, business_id=listing.business_id, event_type="storefront.listing_unpublished",
               target_type="storefront_listing", target_id=str(listing.id), details={"slug": listing.slug})
    return {"listing_id": str(listing_id), "status": "unpublished"}


EXECUTORS = {PUBLISH_ACTION: execute_publish, UNPUBLISH_ACTION: execute_unpublish}
AUTO_EXECUTE_ACTIONS = frozenset(EXECUTORS)
