"""Public (unauthenticated) routes: storefront pages, Stripe webhook, buyer downloads.

These live outside ``/api/v1`` so the owner-JWT middleware does not apply.
Nothing here can change owner data except the signature-verified webhook.
"""

import logging
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from sqlalchemy.orm import Session

from app.api.deps import get_app_settings, get_db
from app.config import Settings
from app.db.models import Deliverable
from app.db.scope import business_scope
from app.integrations.storage import StorageError, get_storage
from app.integrations.stripe_client import StripeError, WebhookSignatureError, verify_webhook
from app.storefront import pages
from app.storefront.orders import (
    DownloadDenied,
    StorefrontUnavailable,
    consume_download,
    create_checkout,
    external_block_reason,
    find_listing,
    process_event,
    resolve_grant,
)

log = logging.getLogger("solo.public")
router = APIRouter(include_in_schema=False)

_NO_STORE = {"Cache-Control": "no-store", "X-Robots-Tag": "noindex", "Referrer-Policy": "no-referrer"}


def _html(content: str, status_code: int = 200) -> HTMLResponse:
    return HTMLResponse(content, status_code=status_code, headers=_NO_STORE)


@router.get("/store/{slug}")
def store_page(slug: str, db: Session = Depends(get_db), settings: Settings = Depends(get_app_settings)):
    found = find_listing(db, slug)
    if found is None:
        return _html(pages.message_page("Not found", "This product does not exist."), 404)
    listing, business = found
    if listing.status == "live":
        from app.websites.service import live_site_base

        site_base = live_site_base(db, settings, business.id)
        if site_base is not None:
            # Milestone 11: the business has its own live site -> product page there.
            return RedirectResponse(f"{site_base}/p/{slug}", status_code=302, headers=_NO_STORE)
    can_buy = listing.status == "live" and external_block_reason(db, settings, business) is None
    return _html(pages.listing_page(listing, can_buy=can_buy))


@router.get("/store/{slug}/image")
def store_image(slug: str, db: Session = Depends(get_db), settings: Settings = Depends(get_app_settings)):
    found = find_listing(db, slug)
    if found is None or found[0].image_deliverable_id is None or found[0].status != "live":
        return Response(status_code=404)
    listing, _ = found
    with business_scope(db, listing.business_id) as scoped:
        image = scoped.get(Deliverable, listing.image_deliverable_id)
    if image is None or not image.mime_type.startswith("image/"):
        return Response(status_code=404)
    try:
        data = get_storage(settings).get(image.storage_path)
    except StorageError:
        return Response(status_code=404)
    return Response(data, media_type=image.mime_type, headers={"Cache-Control": "public, max-age=300"})


@router.post("/store/{slug}/checkout")
def store_checkout(slug: str, db: Session = Depends(get_db), settings: Settings = Depends(get_app_settings)):
    try:
        url = create_checkout(db, settings, slug)
    except StorefrontUnavailable as exc:
        return _html(pages.message_page("Unavailable", str(exc)), 409)
    return RedirectResponse(url, status_code=303, headers=_NO_STORE)


@router.get("/store/{slug}/thanks")
def store_thanks(slug: str, db: Session = Depends(get_db)):
    found = find_listing(db, slug)
    if found is None:
        return _html(pages.message_page("Not found", "This product does not exist."), 404)
    return _html(pages.thanks_page(found[0]))


@router.post("/webhooks/stripe")
async def stripe_webhook(request: Request):
    settings: Settings = request.app.state.settings
    if settings.stripe_webhook_secret is None:
        return JSONResponse({"detail": "Stripe webhooks are not configured."}, status_code=503)
    payload = await request.body()
    try:
        event = verify_webhook(
            payload,
            request.headers.get("stripe-signature"),
            settings.stripe_webhook_secret.get_secret_value(),
            tolerance_seconds=settings.stripe_webhook_tolerance_seconds,
        )
    except WebhookSignatureError as exc:
        log.warning("Rejected Stripe webhook: %s", exc)
        return JSONResponse({"detail": "Invalid signature."}, status_code=400)
    db: Session = request.app.state.session_factory()
    try:
        outcome = process_event(db, settings, event)
    except StripeError as exc:
        log.error("Stripe webhook %s needs retry: %s", event.get("id"), exc)
        return JSONResponse({"detail": "Temporary failure; Stripe will retry."}, status_code=503)
    except Exception:
        log.exception("Stripe webhook %s failed", event.get("id"))
        return JSONResponse({"detail": "Processing failed; Stripe will retry."}, status_code=500)
    finally:
        db.close()
    return JSONResponse({"received": True, "outcome": outcome.outcome})


@router.get("/d/{token}")
def download_index(token: str, db: Session = Depends(get_db)):
    try:
        grant, _order, listing, files = resolve_grant(db, token)
    except DownloadDenied as exc:
        reason = str(exc)
        return _html(pages.message_page("Download unavailable", pages.MESSAGES.get(reason, pages.MESSAGES["invalid"])), 410 if reason != "invalid" else 404)
    remaining = max(0, grant.max_downloads - grant.download_count)
    return _html(pages.download_page(token, listing, files, remaining, grant.expires_at))


@router.get("/d/{token}/{deliverable_id}")
def download_file(token: str, deliverable_id: UUID, db: Session = Depends(get_db),
                  settings: Settings = Depends(get_app_settings)):
    try:
        file, url, data = consume_download(db, settings, token, deliverable_id)
    except DownloadDenied as exc:
        reason = str(exc)
        return _html(pages.message_page("Download unavailable", pages.MESSAGES.get(reason, pages.MESSAGES["invalid"])), 410 if reason != "invalid" else 404)
    except StorageError:
        return _html(pages.message_page("Temporarily unavailable", "Please try again in a minute."), 503)
    if url is not None:
        return RedirectResponse(url, status_code=302, headers=_NO_STORE)
    return Response(
        data,
        media_type=file.mime_type,
        headers={**_NO_STORE, "Content-Disposition": f'attachment; filename="{file.file_name}"'},
    )
