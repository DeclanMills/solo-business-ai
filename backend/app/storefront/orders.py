"""Checkout, Stripe webhook processing, actual-money booking and buyer delivery.

Money rules:
* Revenue, Stripe fees and refunds are booked into ``financial_entries``
  (source ``stripe``), never into ``ai_usage_costs``.
* Each booking has a unique ``external_ref``, and each Stripe event id is
  stored once, so replayed or duplicate webhooks never double-book.
* Orders are created ONLY from signature-verified webhooks, never from the
  browser redirect.
"""

import hashlib
import hmac
import html
import logging
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import Settings
from app.db.models import (
    AuditLog,
    Business,
    Deliverable,
    DownloadGrant,
    ExternalAction,
    FinancialEntry,
    Order,
    StorefrontListing,
    StorefrontRoute,
    StripeEvent,
)
from app.db.scope import business_scope
from app.integrations.email import EmailError, EmailMessage, get_email_sender
from app.integrations.storage import get_storage
from app.integrations.stripe_client import StripeError, from_minor_units, get_stripe
from app.services import emergency_stop

log = logging.getLogger("solo.storefront")


class StorefrontUnavailable(RuntimeError):
    """The listing cannot be bought right now (shown to the buyer politely)."""


class DownloadDenied(PermissionError):
    pass


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _audit(scoped, *, business_id: UUID, event_type: str, target_type: str, target_id: str,
           details: dict, actor_type: str = "system", actor_id: str = "platform:storefront") -> None:
    scoped.add(AuditLog(business_id=business_id, actor_type=actor_type, actor_id=actor_id,
                        event_type=event_type, target_type=target_type, target_id=target_id,
                        details=details, created_at=_now()))


def external_block_reason(session: Session, settings: Settings, business: Business | None) -> str | None:
    """Why an external action (checkout, email) may not run right now, or None."""
    if emergency_stop.get_status(session).active:
        return "emergency stop is active"
    if not settings.external_actions_enabled:
        return "external actions are disabled"
    if business is None or business.status != "active":
        return "business is not active"
    return None


# --- Public lookup -------------------------------------------------------------

def find_listing(session: Session, slug: str) -> tuple[StorefrontListing, Business] | None:
    route = session.execute(
        select(StorefrontRoute).where(StorefrontRoute.slug == slug)
    ).scalar_one_or_none()
    if route is None:
        return None
    with business_scope(session, route.business_id) as scoped:
        listing = scoped.get(StorefrontListing, route.listing_id)
        business = session.execute(
            select(Business).where(Business.id == route.business_id)
        ).scalar_one_or_none()
    if listing is None or business is None:
        return None
    return listing, business


def create_checkout(session: Session, settings: Settings, slug: str) -> str:
    found = find_listing(session, slug)
    if found is None:
        raise StorefrontUnavailable("This product does not exist.")
    listing, business = found
    if listing.status != "live":
        raise StorefrontUnavailable("This product is no longer for sale.")
    reason = external_block_reason(session, settings, business)
    if reason is not None:
        log.warning("Checkout refused for %s: %s", slug, reason)
        raise StorefrontUnavailable("Checkout is temporarily unavailable. Please try again later.")
    from app.websites.service import live_site_base

    # Milestone 11: buyers return to the business's own site (custom domain or
    # its /s/<slug> section) when it has one; otherwise to the legacy page.
    site_base = live_site_base(session, settings, business.id)
    product_url = f"{site_base}/p/{slug}" if site_base else f"{settings.public_base_url}/store/{slug}"
    key = f"checkout-{listing.id}-{uuid.uuid4()}"
    metadata = {"business_id": str(business.id), "listing_id": str(listing.id)}
    try:
        cs = get_stripe(settings).create_checkout_session(
            price_id=listing.stripe_price_id,
            success_url=f"{product_url}/thanks?session_id={{CHECKOUT_SESSION_ID}}",
            cancel_url=product_url,
            metadata=metadata,
            idempotency_key=key,
        )
    except StripeError as exc:
        log.error("Stripe checkout failed for %s: %s", slug, exc)
        raise StorefrontUnavailable("Checkout is temporarily unavailable. Please try again later.") from None
    with business_scope(session, business.id) as scoped:
        scoped.add(ExternalAction(business_id=business.id, provider="stripe",
                                  operation="create_checkout_session", idempotency_key=key,
                                  status="succeeded", external_id=cs.get("id"), created_at=_now()))
        session.commit()
    return cs["url"]


# --- Webhooks ------------------------------------------------------------------

@dataclass
class WebhookOutcome:
    outcome: str
    order_id: UUID | None = None
    deliver: bool = False


def _metadata_ids(obj: dict) -> tuple[UUID, UUID] | None:
    md = obj.get("metadata") or {}
    try:
        return UUID(md["business_id"]), UUID(md["listing_id"])
    except (KeyError, ValueError, TypeError):
        return None


def _book(scoped, *, business_id: UUID, product_id: UUID | None, entry_type: str, amount: Decimal,
          currency: str, category: str, description: str, occurred_at: datetime, external_ref: str,
          session: Session) -> bool:
    if amount <= 0:
        return False
    exists = session.execute(
        select(FinancialEntry.id).where(FinancialEntry.external_ref == external_ref)
    ).first()
    if exists is not None:
        return False
    scoped.add(FinancialEntry(
        business_id=business_id, product_id=product_id, entry_type=entry_type, amount=amount,
        currency=currency.upper(), category=category, description=description[:1000],
        occurred_at=occurred_at, source="stripe", external_ref=external_ref,
    ))
    return True


def _record_fee(scoped, session: Session, order: Order, charge: dict | None,
                balance_txn: dict | None, occurred_at: datetime) -> None:
    if order.fee_amount is not None or not balance_txn or not isinstance(balance_txn, dict):
        return
    fee_minor = int(balance_txn.get("fee") or 0)
    currency = str(balance_txn.get("currency") or order.currency).upper()
    fee = from_minor_units(fee_minor, currency)
    order.fee_amount = fee
    order.fee_currency = currency
    if charge and charge.get("id"):
        order.stripe_charge_id = order.stripe_charge_id or charge["id"]
    _book(scoped, session=session, business_id=order.business_id, product_id=order.product_id,
          entry_type="expense", amount=fee, currency=currency, category="payment_processing_fees",
          description=f"Stripe fee for order {order.id}", occurred_at=occurred_at,
          external_ref=f"stripe:fee:{order.stripe_checkout_session_id}")


def _fulfil_checkout(session: Session, settings: Settings, scoped, obj: dict, business_id: UUID,
                     listing_id: UUID, occurred_at: datetime) -> WebhookOutcome:
    if obj.get("payment_status") != "paid":
        return WebhookOutcome("awaiting_payment")
    existing = session.execute(
        scoped.select(Order).where(Order.stripe_checkout_session_id == obj["id"])
    ).scalar_one_or_none()
    if existing is not None:
        return WebhookOutcome("order_exists", existing.id)
    listing = scoped.get(StorefrontListing, listing_id)
    if listing is None:
        return WebhookOutcome("unknown_listing")
    currency = str(obj.get("currency") or listing.currency).upper()
    amount = from_minor_units(int(obj.get("amount_total") or 0), currency)
    email = ((obj.get("customer_details") or {}).get("email") or obj.get("customer_email") or None)
    pi_id = obj.get("payment_intent") if isinstance(obj.get("payment_intent"), str) else None
    charge = balance_txn = None
    if pi_id:
        pi = get_stripe(settings).retrieve_payment_intent(pi_id)  # raises -> Stripe retries
        charge = pi.get("latest_charge") if isinstance(pi.get("latest_charge"), dict) else None
        balance_txn = charge.get("balance_transaction") if charge else None
    order = Order(
        business_id=business_id, listing_id=listing.id, product_id=listing.product_id,
        stripe_checkout_session_id=obj["id"], stripe_payment_intent_id=pi_id,
        stripe_charge_id=charge.get("id") if charge else None, customer_email=email,
        amount_total=amount, amount_refunded=Decimal("0"), currency=currency, status="paid",
        delivery_status="pending", paid_at=occurred_at, created_at=_now(),
    )
    scoped.add(order)
    session.flush()
    _book(scoped, session=session, business_id=business_id, product_id=listing.product_id,
          entry_type="revenue", amount=amount, currency=currency, category="sales",
          description=f"Stripe sale: {listing.title} (order {order.id})", occurred_at=occurred_at,
          external_ref=f"stripe:revenue:{obj['id']}")
    _record_fee(scoped, session, order, charge, balance_txn if isinstance(balance_txn, dict) else None,
                occurred_at)
    _audit(scoped, business_id=business_id, event_type="order.paid", target_type="order",
           target_id=str(order.id), details={"amount": str(amount), "currency": currency,
                                              "listing_id": str(listing.id),
                                              "fee_recorded": order.fee_amount is not None})
    return WebhookOutcome("order_created", order.id, deliver=True)


def _order_for_charge(session: Session, scoped, charge: dict) -> Order | None:
    pi = charge.get("payment_intent")
    conds = [Order.stripe_charge_id == charge.get("id")]
    if isinstance(pi, str):
        conds.append(Order.stripe_payment_intent_id == pi)
    from sqlalchemy import or_

    return session.execute(scoped.select(Order).where(or_(*conds))).scalars().first()


def _refund(session: Session, scoped, charge: dict, occurred_at: datetime) -> WebhookOutcome:
    order = _order_for_charge(session, scoped, charge)
    if order is None:
        return WebhookOutcome("unknown_order")
    total_refunded = from_minor_units(int(charge.get("amount_refunded") or 0), order.currency)
    delta = total_refunded - order.amount_refunded
    if delta <= 0:
        return WebhookOutcome("refund_already_recorded", order.id)
    _book(scoped, session=session, business_id=order.business_id, product_id=order.product_id,
          entry_type="expense", amount=delta, currency=order.currency, category="refunds",
          description=f"Stripe refund for order {order.id}", occurred_at=occurred_at,
          external_ref=f"stripe:refund:{charge.get('id')}:{int(charge.get('amount_refunded') or 0)}")
    order.amount_refunded = total_refunded
    order.stripe_charge_id = order.stripe_charge_id or charge.get("id")
    fully = total_refunded >= order.amount_total
    order.status = "refunded" if fully else "partially_refunded"
    if fully:
        for grant in session.execute(
            scoped.select(DownloadGrant).where(DownloadGrant.order_id == order.id,
                                               DownloadGrant.revoked_at.is_(None))
        ).scalars():
            grant.revoked_at = _now()
        order.delivery_status = "revoked"
    _audit(scoped, business_id=order.business_id, event_type="order.refunded", target_type="order",
           target_id=str(order.id), details={"refunded_now": str(delta), "refunded_total": str(total_refunded),
                                              "currency": order.currency, "full": fully})
    return WebhookOutcome("refund_recorded", order.id)


def _charge_updated(session: Session, settings: Settings, scoped, charge: dict,
                    occurred_at: datetime) -> WebhookOutcome:
    order = _order_for_charge(session, scoped, charge)
    if order is None:
        return WebhookOutcome("unknown_order")
    if order.fee_amount is not None:
        return WebhookOutcome("fee_already_recorded", order.id)
    bt = charge.get("balance_transaction")
    if isinstance(bt, str):
        bt = get_stripe(settings).retrieve_balance_transaction(bt)
    if not isinstance(bt, dict):
        return WebhookOutcome("fee_not_available_yet", order.id)
    _record_fee(scoped, session, order, charge, bt, occurred_at)
    return WebhookOutcome("fee_recorded", order.id)


HANDLED_EVENTS = (
    "checkout.session.completed",
    "checkout.session.async_payment_succeeded",
    "charge.refunded",
    "charge.updated",
)


def process_event(session: Session, settings: Settings, event: dict[str, Any]) -> WebhookOutcome:
    """Apply one verified Stripe event exactly once."""
    etype = event.get("type")
    if etype not in HANDLED_EVENTS:
        return WebhookOutcome("ignored_event_type")
    obj = (event.get("data") or {}).get("object") or {}
    ids = _metadata_ids(obj)
    if ids is None and etype.startswith("charge.") and isinstance(obj.get("payment_intent"), str):
        pi = get_stripe(settings).retrieve_payment_intent(obj["payment_intent"])
        ids = _metadata_ids(pi)
    if ids is None:
        return WebhookOutcome("ignored_not_ours")
    business_id, listing_id = ids
    if bool(event.get("livemode")) != settings.stripe_live_key:
        log.warning("Ignoring Stripe event %s: livemode does not match the configured key", event.get("id"))
        return WebhookOutcome("ignored_livemode_mismatch")
    occurred_at = datetime.fromtimestamp(int(event.get("created") or _now().timestamp()), tz=timezone.utc)
    try:
        with business_scope(session, business_id) as scoped:
            if session.execute(
                select(StripeEvent.id).where(StripeEvent.event_id == event["id"])
            ).first() is not None:
                return WebhookOutcome("duplicate_event")
            if etype.startswith("checkout.session."):
                result = _fulfil_checkout(session, settings, scoped, obj, business_id, listing_id, occurred_at)
            elif etype == "charge.refunded":
                result = _refund(session, scoped, obj, occurred_at)
            else:
                result = _charge_updated(session, settings, scoped, obj, occurred_at)
            scoped.add(StripeEvent(business_id=business_id, event_id=event["id"], event_type=etype,
                                   livemode=bool(event.get("livemode")), outcome=result.outcome,
                                   processed_at=_now()))
            session.commit()
    except IntegrityError:
        # A concurrent delivery of the same event (or same checkout) won the race.
        session.rollback()
        return WebhookOutcome("duplicate_event")
    except Exception:
        session.rollback()
        raise
    if result.deliver and result.order_id is not None:
        deliver_order(session, settings, business_id=business_id, order_id=result.order_id,
                      actor_type="system", actor_id="platform:storefront")
    return result


# --- Delivery ------------------------------------------------------------------

def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def make_token(business_id: UUID, grant_id: UUID, secret: str) -> str:
    return f"{business_id.hex}{grant_id.hex}{secret}"


def parse_token(token: str) -> tuple[UUID, UUID, str]:
    if len(token) < 64 + 20 or len(token) > 200:
        raise DownloadDenied("invalid")
    try:
        return UUID(hex=token[:32]), UUID(hex=token[32:64]), token[64:]
    except ValueError:
        raise DownloadDenied("invalid") from None


@dataclass
class DeliveryResult:
    status: str
    detail: str | None
    download_url: str | None


def _email(listing: StorefrontListing, url: str, expires_at: datetime, max_downloads: int) -> tuple[str, str, str]:
    subject = f"Your download: {listing.title}"
    expiry = expires_at.strftime("%d %b %Y %H:%M UTC")
    text = (
        f"Thank you for your purchase of {listing.title}.\n\n"
        f"Download your files here:\n{url}\n\n"
        f"This link works until {expiry} and allows up to {max_downloads} downloads.\n"
    )
    t = html.escape(listing.title)
    body = (
        f"<div style=\"font-family:system-ui,Arial,sans-serif;max-width:560px;margin:auto;color:#111\">"
        f"<h2 style=\"margin:0 0 12px\">Thank you for your purchase</h2>"
        f"<p>Your files for <strong>{t}</strong> are ready.</p>"
        f"<p><a href=\"{html.escape(url)}\" style=\"display:inline-block;background:#111;color:#fff;"
        f"padding:12px 20px;border-radius:8px;text-decoration:none\">Download your files</a></p>"
        f"<p style=\"color:#555;font-size:13px\">This link works until {expiry} and allows up to "
        f"{max_downloads} downloads. Keep this email safe.</p></div>"
    )
    return subject, body, text


def deliver_order(session: Session, settings: Settings, *, business_id: UUID, order_id: UUID,
                  actor_type: str, actor_id: str) -> DeliveryResult:
    """Issue a fresh download link (revoking older ones) and email it to the buyer."""
    with business_scope(session, business_id) as scoped:
        order = scoped.get(Order, order_id)
        if order is None:
            raise LookupError("Order not found.")
        if order.status == "refunded":
            return DeliveryResult("revoked", "Order was fully refunded.", None)
        business = session.execute(select(Business).where(Business.id == business_id)).scalar_one()
        listing = scoped.get(StorefrontListing, order.listing_id)
        reason = external_block_reason(session, settings, business)
        if reason is not None or not order.customer_email:
            order.delivery_status = "pending"
            order.delivery_error = reason or "No buyer email on the order."
            _audit(scoped, business_id=business_id, event_type="order.delivery_deferred",
                   target_type="order", target_id=str(order.id), details={"reason": order.delivery_error},
                   actor_type=actor_type, actor_id=actor_id)
            session.commit()
            return DeliveryResult("pending", order.delivery_error, None)
        for old in session.execute(
            scoped.select(DownloadGrant).where(DownloadGrant.order_id == order.id,
                                               DownloadGrant.revoked_at.is_(None))
        ).scalars():
            old.revoked_at = _now()
        secret = secrets.token_urlsafe(32)
        grant = DownloadGrant(business_id=business_id, order_id=order.id, token_sha256=_hash(secret),
                              expires_at=_now() + timedelta(hours=settings.download_link_ttl_hours),
                              max_downloads=settings.download_link_max_downloads, download_count=0,
                              created_at=_now())
        scoped.add(grant)
        session.flush()
        from app.websites.service import live_site_base

        site_base = live_site_base(session, settings, business_id)
        url = f"{site_base or settings.public_base_url}/d/{make_token(business_id, grant.id, secret)}"
        subject, body_html, body_text = _email(listing, url, grant.expires_at, grant.max_downloads)
        key = f"delivery-{order.id}-{grant.id}"
        sender = get_email_sender(settings)
        try:
            sent = sender.send(EmailMessage(to=order.customer_email, subject=subject, html=body_html,
                                            text=body_text), idempotency_key=key)
        except EmailError as exc:
            grant.revoked_at = _now()
            order.delivery_status = "failed"
            order.delivery_error = str(exc)[:1000]
            scoped.add(ExternalAction(business_id=business_id, provider=getattr(sender, "provider", "email"),
                                      operation="send_delivery_email", idempotency_key=key, status="failed",
                                      error=order.delivery_error, created_at=_now()))
            _audit(scoped, business_id=business_id, event_type="order.delivery_failed", target_type="order",
                   target_id=str(order.id), details={"error": order.delivery_error},
                   actor_type=actor_type, actor_id=actor_id)
            session.commit()
            return DeliveryResult("failed", order.delivery_error, None)
        order.delivery_status = "sent"
        order.delivery_error = None
        order.delivered_at = _now()
        scoped.add(ExternalAction(business_id=business_id, provider=sent.provider,
                                  operation="send_delivery_email", idempotency_key=key, status="succeeded",
                                  external_id=sent.message_id, created_at=_now()))
        _audit(scoped, business_id=business_id, event_type="order.delivered", target_type="order",
               target_id=str(order.id), details={"provider": sent.provider, "grant_id": str(grant.id)},
               actor_type=actor_type, actor_id=actor_id)
        session.commit()
    # Only reveal the link to the owner when email is in local console mode.
    return DeliveryResult("sent", None, url if sent.provider == "console" else None)


def resolve_grant(session: Session, token: str) -> tuple[DownloadGrant, Order, StorefrontListing, list[Deliverable]]:
    business_id, grant_id, secret = parse_token(token)
    with business_scope(session, business_id) as scoped:
        grant = scoped.get(DownloadGrant, grant_id)
        if grant is None or not hmac.compare_digest(grant.token_sha256, _hash(secret)):
            raise DownloadDenied("invalid")
        if grant.revoked_at is not None:
            raise DownloadDenied("revoked")
        if _aware(grant.expires_at) <= _now():
            raise DownloadDenied("expired")
        order = scoped.get(Order, grant.order_id)
        if order is None or order.status == "refunded":
            raise DownloadDenied("revoked")
        listing = scoped.get(StorefrontListing, order.listing_id)
        files = []
        for did in listing.deliverable_ids:
            row = scoped.get(Deliverable, UUID(str(did)))
            if row is not None:
                files.append(row)
        return grant, order, listing, files


def consume_download(session: Session, settings: Settings, token: str, deliverable_id: UUID) -> tuple[Deliverable, str | None, bytes | None]:
    """Count one download atomically; return (file, signed_url) or (file, bytes) for local storage."""
    grant, _order, _listing, files = resolve_grant(session, token)
    target = next((f for f in files if f.id == deliverable_id), None)
    if target is None:
        raise DownloadDenied("invalid")
    with business_scope(session, grant.business_id):
        res = session.execute(
            update(DownloadGrant)
            .where(DownloadGrant.id == grant.id, DownloadGrant.business_id == grant.business_id,
                   DownloadGrant.download_count < DownloadGrant.max_downloads,
                   DownloadGrant.revoked_at.is_(None))
            .values(download_count=DownloadGrant.download_count + 1, last_download_at=_now())
        )
        if res.rowcount != 1:
            session.rollback()
            raise DownloadDenied("limit")
        session.commit()
    storage = get_storage(settings)
    url = storage.signed_url(target.storage_path, expires_in=settings.signed_url_ttl_seconds,
                             download_name=target.file_name)
    if url is not None:
        return target, url, None
    return target, None, storage.get(target.storage_path)
