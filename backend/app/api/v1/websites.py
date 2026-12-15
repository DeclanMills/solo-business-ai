"""Owner endpoints for business websites and custom domains (Milestone 11)."""

from datetime import datetime, timezone
from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.api.deps import get_app_settings, get_db
from app.auth.permissions import BusinessContext, require_business_access, require_not_archived
from app.config import Settings
from app.db.models import BusinessDomain, StorefrontListing, Task, WebsiteVersion
from app.db.scope import business_scope
from app.websites import render
from app.websites.domains import DomainError, check_domain, dns_instructions
from app.websites.service import (
    OPEN_TASK_STATUSES,
    WEBSITE_ROLE,
    WebsiteError,
    live_site_base,
    propose_domain,
    propose_existing_version,
    queue_website_task,
    remove_domain,
)

router = APIRouter(tags=["websites"])

PreviewPage = Literal["home", "products", "about", "contact", "refunds", "terms", "privacy"]


class VersionOut(BaseModel):
    id: UUID
    version: int
    status: str
    created_by: str
    approval_id: UUID | None
    source_task_id: UUID | None
    created_at: datetime
    published_at: datetime | None
    display_name: str | None = None


class DomainOut(BaseModel):
    id: UUID
    hostname: str
    status: str
    is_primary: bool
    approval_id: UUID | None
    check_status: str
    check_detail: dict[str, Any]
    last_checked_at: datetime | None
    created_at: datetime


class WebsiteOverview(BaseModel):
    business_id: UUID
    live_version: int | None
    live_url: str | None
    section_url: str | None
    open_task_id: UUID | None
    open_task_status: str | None
    cname_target: str | None
    versions: list[VersionOut]
    domains: list[DomainOut]


class RedesignRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    notes: str | None = Field(default=None, max_length=2000)


class DomainRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    hostname: str = Field(min_length=3, max_length=253)
    make_primary: bool = True


class ApprovalRef(BaseModel):
    approval_id: UUID
    status: str
    summary: str


class DomainProposal(BaseModel):
    domain: DomainOut
    approval: ApprovalRef
    dns: dict[str, Any]


class TaskRef(BaseModel):
    task_id: UUID
    status: str
    title: str


def _version_out(row: WebsiteVersion) -> VersionOut:
    out = VersionOut.model_validate(row, from_attributes=True)
    out.display_name = ((row.spec or {}).get("brand") or {}).get("display_name")
    return out


def _domain_out(row: BusinessDomain) -> DomainOut:
    return DomainOut.model_validate(row, from_attributes=True)


@router.get("/businesses/{business_id}/website", response_model=WebsiteOverview)
def website_overview(
    ctx: BusinessContext = Depends(require_business_access),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> WebsiteOverview:
    bid = ctx.business_id
    with business_scope(db, bid) as scoped:
        versions = db.execute(
            scoped.select(WebsiteVersion).order_by(WebsiteVersion.version.desc()).limit(50)
        ).scalars().all()
        domains = db.execute(
            scoped.select(BusinessDomain).order_by(BusinessDomain.created_at.desc())
        ).scalars().all()
        open_task = db.execute(
            scoped.select(Task).where(Task.assigned_agent == WEBSITE_ROLE, Task.status.in_(OPEN_TASK_STATUSES))
            .order_by(Task.created_at.desc())
        ).scalars().first()
    live = next((v for v in versions if v.status == "live"), None)
    base = live_site_base(db, settings, bid) if live else None
    section = f"{settings.public_base_url or ''}/s/{ctx.business.slug}" if live else None
    return WebsiteOverview(
        business_id=bid, live_version=live.version if live else None, live_url=base, section_url=section,
        open_task_id=open_task.id if open_task else None, open_task_status=open_task.status if open_task else None,
        cname_target=settings.site_cname_target, versions=[_version_out(v) for v in versions],
        domains=[_domain_out(d) for d in domains],
    )


@router.get("/businesses/{business_id}/website/versions/{version_id}/preview")
def preview_version(
    version_id: UUID,
    page: PreviewPage = "home",
    ctx: BusinessContext = Depends(require_business_access),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Render any version (draft, pending, live or superseded) for the owner. Not public."""
    with business_scope(db, ctx.business_id) as scoped:
        row = scoped.get(WebsiteVersion, version_id)
        if row is None:
            raise HTTPException(status_code=404, detail="Website version not found.")
        listings = list(db.execute(
            scoped.select(StorefrontListing).where(StorefrontListing.status == "live")
            .order_by(StorefrontListing.published_at.desc())
        ).scalars().all())
    spec = row.spec
    prefix = f"/s/{ctx.business.slug}"
    canonical = prefix
    if page == "home":
        html = render.home_page(spec, listings, prefix=prefix, canonical=canonical, noindex=True)
    elif page == "products":
        html = render.catalogue_page(spec, listings, prefix=prefix, canonical=canonical, noindex=True)
    elif page == "about":
        html = render.about_page(spec, prefix=prefix, canonical=canonical, noindex=True)
    elif page == "contact":
        html = render.contact_page(spec, prefix=prefix, canonical=canonical, reply_to=None, noindex=True)
    else:
        html = render.legal_page(spec, page, prefix=prefix, canonical=canonical, noindex=True)
    return {"version_id": str(row.id), "version": row.version, "status": row.status, "page": page, "html": html}


@router.post("/businesses/{business_id}/website/redesign", response_model=TaskRef,
             status_code=status.HTTP_201_CREATED)
def request_redesign(
    body: RedesignRequest | None = None,
    ctx: BusinessContext = Depends(require_not_archived),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> TaskRef:
    notes = (body.notes or "").strip() if body else ""
    description = (
        "Owner requested a website redesign. Produce a complete new website_spec from the real business data "
        "and live listings." + (f"\nOwner notes: {notes}" if notes else "")
    )
    try:
        task = queue_website_task(db, settings, business_id=ctx.business_id, title="Redesign the business website",
                                  description=description, actor_type="owner", actor_id=ctx.owner.user_id)
    except WebsiteError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    return TaskRef(task_id=task.id, status=task.status, title=task.title)


@router.post("/businesses/{business_id}/website/versions/{version_id}/propose", response_model=ApprovalRef,
             status_code=status.HTTP_201_CREATED)
def propose_version(
    version_id: UUID,
    ctx: BusinessContext = Depends(require_not_archived),
    db: Session = Depends(get_db),
) -> ApprovalRef:
    try:
        approval = propose_existing_version(db, business_id=ctx.business_id, version_id=version_id,
                                            owner_id=ctx.owner.user_id)
    except (WebsiteError, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    return ApprovalRef(approval_id=approval.id, status=approval.status, summary=approval.summary)


@router.post("/businesses/{business_id}/website/domains", response_model=DomainProposal,
             status_code=status.HTTP_201_CREATED)
def add_domain(
    body: DomainRequest,
    ctx: BusinessContext = Depends(require_not_archived),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> DomainProposal:
    try:
        domain, approval = propose_domain(db, settings, business_id=ctx.business_id, hostname=body.hostname,
                                          make_primary=body.make_primary, owner_id=ctx.owner.user_id)
    except DomainError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    except WebsiteError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    return DomainProposal(
        domain=_domain_out(domain),
        approval=ApprovalRef(approval_id=approval.id, status=approval.status, summary=approval.summary),
        dns=dns_instructions(domain.hostname, settings),
    )


def _get_domain(db: Session, business_id: UUID, domain_id: UUID) -> BusinessDomain:
    with business_scope(db, business_id) as scoped:
        row = scoped.get(BusinessDomain, domain_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Domain not found.")
    return row


@router.get("/businesses/{business_id}/website/domains/{domain_id}/dns")
def domain_dns(
    domain_id: UUID,
    ctx: BusinessContext = Depends(require_business_access),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> dict[str, Any]:
    return dns_instructions(_get_domain(db, ctx.business_id, domain_id).hostname, settings)


@router.post("/businesses/{business_id}/website/domains/{domain_id}/check", response_model=DomainOut)
def check_domain_status(
    domain_id: UUID,
    request: Request,
    ctx: BusinessContext = Depends(require_business_access),
    db: Session = Depends(get_db),
) -> DomainOut:
    """Read-only DNS + HTTPS probe; stores the result on the domain row."""
    hostname = _get_domain(db, ctx.business_id, domain_id).hostname
    result = check_domain(hostname, resolver=getattr(request.app.state, "domain_resolver", None),
                          transport=getattr(request.app.state, "domain_http_transport", None))
    with business_scope(db, ctx.business_id) as scoped:
        row = scoped.get(BusinessDomain, domain_id)
        row.check_status = result["check_status"]
        row.check_detail = result
        row.last_checked_at = datetime.now(timezone.utc)
        db.commit()
    with business_scope(db, ctx.business_id) as scoped:
        return _domain_out(scoped.get(BusinessDomain, domain_id))


@router.delete("/businesses/{business_id}/website/domains/{domain_id}", response_model=DomainOut)
def delete_domain(
    domain_id: UUID,
    ctx: BusinessContext = Depends(require_business_access),
    db: Session = Depends(get_db),
) -> DomainOut:
    try:
        row = remove_domain(db, business_id=ctx.business_id, domain_id=domain_id, owner_id=ctx.owner.user_id)
    except WebsiteError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None
    return _domain_out(row)
