"""Public business websites: ``/s/<business-slug>/...`` on the shared domain,
and the same routes on a custom domain (rewritten by HostRoutingMiddleware).

Isolation: every route resolves the business from the URL (or the custom
host), then only reads that business's rows inside its RLS scope. Listings,
images and download tokens belonging to another business return 404.
"""

from uuid import UUID

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response
from sqlalchemy.orm import Session

from app.api.deps import get_app_settings, get_db
from app.config import Settings
from app.db.models import Deliverable, StorefrontListing
from app.db.scope import business_scope
from app.integrations.storage import StorageError, get_storage
from app.storefront import pages as store_pages
from app.storefront.orders import (
    DownloadDenied,
    StorefrontUnavailable,
    consume_download,
    create_checkout,
    external_block_reason,
    find_listing,
    parse_token,
    resolve_grant,
)
from app.websites import render
from app.websites.service import Site, resolve_site

router = APIRouter(include_in_schema=False)

_PAGE_HEADERS = {"Cache-Control": "public, max-age=60", "Referrer-Policy": "strict-origin-when-cross-origin",
                 "X-Content-Type-Options": "nosniff"}
_PRIVATE = {"Cache-Control": "no-store", "X-Robots-Tag": "noindex", "Referrer-Policy": "no-referrer"}


def _not_found() -> HTMLResponse:
    return HTMLResponse(store_pages.message_page("Not found", "This page does not exist."), status_code=404,
                        headers=_PRIVATE)


def _prefix(request: Request, bslug: str) -> str:
    return "" if getattr(request.state, "site_host", None) else f"/s/{bslug}"


class _Ctx:
    def __init__(self, site: Site, prefix: str) -> None:
        self.site = site
        self.prefix = prefix
        self.spec = site.version.spec
        self.canonical = site.canonical_base


def _load(request: Request, bslug: str, db: Session, settings: Settings) -> _Ctx | Response:
    site = resolve_site(db, settings, bslug)
    if site is None:
        return _not_found()
    if site.business.status in ("paused", "archived"):
        return HTMLResponse(render.unavailable_page(site.business.name), status_code=503, headers=_PRIVATE)
    return _Ctx(site, _prefix(request, bslug))


def _live_listings(db: Session, business_id: UUID) -> list[StorefrontListing]:
    with business_scope(db, business_id) as scoped:
        return list(db.execute(
            scoped.select(StorefrontListing).where(StorefrontListing.status == "live")
            .order_by(StorefrontListing.published_at.desc())
        ).scalars().all())


def _site_listing(db: Session, ctx: _Ctx, lslug: str) -> StorefrontListing | None:
    found = find_listing(db, lslug)
    if found is None or found[0].business_id != ctx.site.business.id or found[0].status != "live":
        return None
    return found[0]


def _html(content: str, status_code: int = 200) -> HTMLResponse:
    return HTMLResponse(content, status_code=status_code, headers=_PAGE_HEADERS)


@router.get("/s/{bslug}")
@router.get("/s/{bslug}/")
def site_home(bslug: str, request: Request, db: Session = Depends(get_db),
              settings: Settings = Depends(get_app_settings)):
    ctx = _load(request, bslug, db, settings)
    if isinstance(ctx, Response):
        return ctx
    listings = _live_listings(db, ctx.site.business.id)
    return _html(render.home_page(ctx.spec, listings, prefix=ctx.prefix, canonical=ctx.canonical))


@router.get("/s/{bslug}/products")
def site_catalogue(bslug: str, request: Request, db: Session = Depends(get_db),
                   settings: Settings = Depends(get_app_settings)):
    ctx = _load(request, bslug, db, settings)
    if isinstance(ctx, Response):
        return ctx
    listings = _live_listings(db, ctx.site.business.id)
    return _html(render.catalogue_page(ctx.spec, listings, prefix=ctx.prefix, canonical=ctx.canonical))


@router.get("/s/{bslug}/about")
def site_about(bslug: str, request: Request, db: Session = Depends(get_db),
               settings: Settings = Depends(get_app_settings)):
    ctx = _load(request, bslug, db, settings)
    if isinstance(ctx, Response):
        return ctx
    return _html(render.about_page(ctx.spec, prefix=ctx.prefix, canonical=ctx.canonical))


@router.get("/s/{bslug}/contact")
def site_contact(bslug: str, request: Request, db: Session = Depends(get_db),
                 settings: Settings = Depends(get_app_settings)):
    ctx = _load(request, bslug, db, settings)
    if isinstance(ctx, Response):
        return ctx
    return _html(render.contact_page(ctx.spec, prefix=ctx.prefix, canonical=ctx.canonical,
                                     reply_to=settings.email_reply_to))


@router.get("/s/{bslug}/legal/{kind}")
def site_legal(bslug: str, kind: str, request: Request, db: Session = Depends(get_db),
               settings: Settings = Depends(get_app_settings)):
    ctx = _load(request, bslug, db, settings)
    if isinstance(ctx, Response):
        return ctx
    if kind not in render.LEGAL_PAGES:
        return _not_found()
    return _html(render.legal_page(ctx.spec, kind, prefix=ctx.prefix, canonical=ctx.canonical))


@router.get("/s/{bslug}/sitemap.xml")
def site_sitemap(bslug: str, request: Request, db: Session = Depends(get_db),
                 settings: Settings = Depends(get_app_settings)):
    ctx = _load(request, bslug, db, settings)
    if isinstance(ctx, Response):
        return ctx
    listings = _live_listings(db, ctx.site.business.id)
    return Response(render.sitemap_xml(ctx.canonical, listings), media_type="application/xml",
                    headers=_PAGE_HEADERS)


@router.get("/s/{bslug}/robots.txt")
def site_robots(bslug: str, request: Request, db: Session = Depends(get_db),
                settings: Settings = Depends(get_app_settings)):
    ctx = _load(request, bslug, db, settings)
    if isinstance(ctx, Response):
        return ctx
    return PlainTextResponse(render.robots_txt(ctx.canonical, ctx.prefix), headers=_PAGE_HEADERS)


@router.get("/s/{bslug}/p/{lslug}")
def site_product(bslug: str, lslug: str, request: Request, db: Session = Depends(get_db),
                 settings: Settings = Depends(get_app_settings)):
    ctx = _load(request, bslug, db, settings)
    if isinstance(ctx, Response):
        return ctx
    listing = _site_listing(db, ctx, lslug)
    if listing is None:
        return _not_found()
    can_buy = external_block_reason(db, settings, ctx.site.business) is None
    return _html(render.product_page(ctx.spec, listing, prefix=ctx.prefix, canonical=ctx.canonical,
                                     can_buy=can_buy))


@router.get("/s/{bslug}/p/{lslug}/image")
def site_product_image(bslug: str, lslug: str, request: Request, db: Session = Depends(get_db),
                       settings: Settings = Depends(get_app_settings)):
    ctx = _load(request, bslug, db, settings)
    if isinstance(ctx, Response):
        return ctx
    listing = _site_listing(db, ctx, lslug)
    if listing is None or listing.image_deliverable_id is None:
        return Response(status_code=404)
    with business_scope(db, listing.business_id) as scoped:
        image = scoped.get(Deliverable, listing.image_deliverable_id)
    if image is None or not image.mime_type.startswith("image/"):
        return Response(status_code=404)
    try:
        data = get_storage(settings).get(image.storage_path)
    except StorageError:
        return Response(status_code=404)
    return Response(data, media_type=image.mime_type, headers={"Cache-Control": "public, max-age=300"})


@router.post("/s/{bslug}/p/{lslug}/checkout")
def site_checkout(bslug: str, lslug: str, request: Request, db: Session = Depends(get_db),
                  settings: Settings = Depends(get_app_settings)):
    ctx = _load(request, bslug, db, settings)
    if isinstance(ctx, Response):
        return ctx
    listing = _site_listing(db, ctx, lslug)
    if listing is None:
        return _not_found()
    try:
        url = create_checkout(db, settings, lslug)
    except StorefrontUnavailable as exc:
        return HTMLResponse(render.message_page(ctx.spec, prefix=ctx.prefix, title="Unavailable", message=str(exc)),
                            status_code=409, headers=_PRIVATE)
    return RedirectResponse(url, status_code=303, headers=_PRIVATE)


@router.get("/s/{bslug}/p/{lslug}/thanks")
def site_thanks(bslug: str, lslug: str, request: Request, db: Session = Depends(get_db),
                settings: Settings = Depends(get_app_settings)):
    ctx = _load(request, bslug, db, settings)
    if isinstance(ctx, Response):
        return ctx
    found = find_listing(db, lslug)
    if found is None or found[0].business_id != ctx.site.business.id:
        return _not_found()
    return HTMLResponse(render.thanks_page(ctx.spec, found[0], prefix=ctx.prefix), headers=_PRIVATE)


def _grant_belongs(token: str, ctx: _Ctx) -> bool:
    try:
        business_id, _, _ = parse_token(token)
    except DownloadDenied:
        return False
    return business_id == ctx.site.business.id


def _denied(ctx: _Ctx, reason: str) -> HTMLResponse:
    message = store_pages.MESSAGES.get(reason, store_pages.MESSAGES["invalid"])
    return HTMLResponse(render.message_page(ctx.spec, prefix=ctx.prefix, title="Download unavailable",
                                            message=message),
                        status_code=410 if reason != "invalid" else 404, headers=_PRIVATE)


def _load_for_download(request: Request, bslug: str, db: Session, settings: Settings) -> _Ctx | Response:
    # Buyers keep access to what they paid for even if the business was paused
    # later (same rule as the shared /d/ route), so only a missing site is a 404.
    site = resolve_site(db, settings, bslug)
    if site is None:
        return _not_found()
    return _Ctx(site, _prefix(request, bslug))


@router.get("/s/{bslug}/d/{token}")
def site_download_index(bslug: str, token: str, request: Request, db: Session = Depends(get_db),
                        settings: Settings = Depends(get_app_settings)):
    ctx = _load_for_download(request, bslug, db, settings)
    if isinstance(ctx, Response):
        return ctx
    if not _grant_belongs(token, ctx):
        return _denied(ctx, "invalid")
    try:
        grant, _order, listing, files = resolve_grant(db, token)
    except DownloadDenied as exc:
        return _denied(ctx, str(exc))
    remaining = max(0, grant.max_downloads - grant.download_count)
    return HTMLResponse(render.download_page(ctx.spec, prefix=ctx.prefix, token=token, listing=listing,
                                             files=files, remaining=remaining, expires_at=grant.expires_at),
                        headers=_PRIVATE)


@router.get("/s/{bslug}/d/{token}/{deliverable_id}")
def site_download_file(bslug: str, token: str, deliverable_id: UUID, request: Request,
                       db: Session = Depends(get_db), settings: Settings = Depends(get_app_settings)):
    ctx = _load_for_download(request, bslug, db, settings)
    if isinstance(ctx, Response):
        return ctx
    if not _grant_belongs(token, ctx):
        return _denied(ctx, "invalid")
    try:
        file, url, data = consume_download(db, settings, token, deliverable_id)
    except DownloadDenied as exc:
        return _denied(ctx, str(exc))
    except StorageError:
        return HTMLResponse(render.message_page(ctx.spec, prefix=ctx.prefix, title="Temporarily unavailable",
                                                message="Please try again in a minute."),
                            status_code=503, headers=_PRIVATE)
    if url is not None:
        return RedirectResponse(url, status_code=302, headers=_PRIVATE)
    return Response(data, media_type=file.mime_type,
                    headers={**_PRIVATE, "Content-Disposition": f'attachment; filename="{file.file_name}"'})
