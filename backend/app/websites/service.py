"""Business websites: versions, approval executors, routing lookup, Website Agent tasks.

Governance
----------
* The Website Agent only ever creates a ``pending`` version plus a
  ``publish_website`` approval. Nothing is public until the owner approves and
  the executor runs (all approval gates apply: emergency stop, business
  paused/archived, ``EXTERNAL_ACTIONS_ENABLED``).
* Rejecting a ``publish_website`` approval returns that version to ``draft``;
  the previously live version stays live.
* Custom domains are attached only by an executed ``attach_domain`` approval.

Routing
-------
``website_routes`` is the public lookup table (``slug:<business-slug>`` and
``host:<hostname>``). Business rows themselves are RLS-protected, so anonymous
page requests find the business through this table and then enter that
business's scope.
"""

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import Settings
from app.db.models import (
    Approval,
    AuditLog,
    Business,
    BusinessDomain,
    Task,
    WebsiteRoute,
    WebsiteVersion,
)
from app.db.scope import business_scope
from app.websites.spec import WebsiteSpecError, validate_spec

log = logging.getLogger("solo.websites")

PUBLISH_WEBSITE_ACTION = "publish_website"
ATTACH_DOMAIN_ACTION = "attach_domain"
WEBSITE_ROLE = "website"
OPEN_TASK_STATUSES = ("queued", "claimed", "running", "awaiting_approval")


class WebsiteError(ValueError):
    pass


def _now() -> datetime:
    return datetime.now(timezone.utc)


def slug_key(slug: str) -> str:
    return f"slug:{slug}"


def host_key(hostname: str) -> str:
    return f"host:{hostname.lower()}"


def _audit(scoped, *, business_id: UUID, event_type: str, target_type: str, target_id: str,
           details: dict, actor_type: str = "system", actor_id: str | None = "platform:website") -> None:
    scoped.add(AuditLog(
        business_id=business_id, actor_type=actor_type, actor_id=actor_id, event_type=event_type,
        target_type=target_type, target_id=target_id, details=details, created_at=_now(),
    ))


def _business(session: Session, business_id: UUID) -> Business | None:
    # Must be called inside business_scope(business_id) (RLS on businesses).
    return session.execute(select(Business).where(Business.id == business_id)).scalar_one_or_none()


# --- Versions -----------------------------------------------------------------------

def next_version_number(session: Session, scoped, business_id: UUID) -> int:
    current = session.execute(
        select(func.max(WebsiteVersion.version)).where(WebsiteVersion.business_id == business_id)
    ).scalar()
    return int(current or 0) + 1


def publish_summary(business: Business | None, version: int, spec: dict[str, Any]) -> str:
    brand = spec.get("brand") or {}
    name = brand.get("display_name") or (business.name if business else "business")
    return (
        f"PUBLISH WEBSITE v{version} for '{name}': brand, home, catalogue (live listings), "
        "about, contact and legal TEMPLATE pages. Approving makes this version the live site; "
        "the previous live version is kept as history. Preview it on the dashboard Websites page."
    )[:2000]


def add_pending_version(session: Session, scoped, *, business_id: UUID, spec: dict[str, Any],
                        approval_id: UUID, task_id: UUID | None, created_by: str) -> WebsiteVersion:
    """Store an already-validated spec as a ``pending`` version linked to its approval."""
    row = WebsiteVersion(
        business_id=business_id,
        version=next_version_number(session, scoped, business_id),
        spec=spec,
        status="pending",
        source_task_id=task_id,
        approval_id=approval_id,
        created_by=created_by,
        created_at=_now(),
    )
    scoped.add(row)
    session.flush()
    _audit(scoped, business_id=business_id, event_type="website.version_proposed",
           target_type="website_version", target_id=str(row.id),
           details={"version": row.version, "approval_id": str(approval_id)},
           actor_type="agent" if created_by.startswith("agent:") else "system", actor_id=created_by)
    return row


def propose_existing_version(session: Session, *, business_id: UUID, version_id: UUID,
                             owner_id: str) -> Approval:
    """Owner re-submits a draft (e.g. after rejecting it earlier) for publishing."""
    try:
        with business_scope(session, business_id) as scoped:
            row = scoped.get(WebsiteVersion, version_id)
            if row is None:
                raise WebsiteError("Website version not found.")
            if row.status != "draft":
                raise WebsiteError(f"Only draft versions can be proposed (this one is {row.status}).")
            validate_spec(row.spec)
            business = _business(session, business_id)
            approval = Approval(
                business_id=business_id, task_id=None, action_type=PUBLISH_WEBSITE_ACTION,
                summary=publish_summary(business, row.version, row.spec),
                payload={"version_id": str(row.id), "version": row.version},
                status="pending", requested_by="owner",
                idempotency_key=f"publish-website:{row.id}:{_now().isoformat()}",
                execution_status="not_executed", created_at=_now(),
            )
            scoped.add(approval)
            session.flush()
            row.status = "pending"
            row.approval_id = approval.id
            _audit(scoped, business_id=business_id, event_type="approval.requested", target_type="approval",
                   target_id=str(approval.id), details={"action_type": PUBLISH_WEBSITE_ACTION,
                                                        "version": row.version},
                   actor_type="owner", actor_id=owner_id)
            session.commit()
            return approval
    except Exception:
        session.rollback()
        raise


def execute_publish_website(session: Session, settings: Settings, approval: Approval) -> dict[str, Any]:
    version_id = UUID(str(approval.payload.get("version_id")))
    business_id = approval.business_id
    with business_scope(session, business_id) as scoped:
        row = scoped.get(WebsiteVersion, version_id)
        if row is None:
            raise WebsiteError("Website version not found.")
        if row.status == "live" and row.approval_id == approval.id:
            return {"version_id": str(row.id), "version": row.version, "already_live": True}
        if row.status != "pending" or row.approval_id != approval.id:
            raise WebsiteError(f"Website version is {row.status}, not pending for this approval.")
        validate_spec(row.spec)  # defence in depth: the stored spec must still be valid
        business = _business(session, business_id)
        if business is None:
            raise WebsiteError("Business not found.")
        previous = session.execute(
            scoped.select(WebsiteVersion).where(WebsiteVersion.status == "live")
        ).scalars().all()
        for old in previous:
            old.status = "superseded"
        session.flush()  # free the one-live-per-business unique index first
        now = _now()
        row.status = "live"
        row.published_at = now
        if session.get(WebsiteRoute, slug_key(business.slug)) is None:
            scoped.add(WebsiteRoute(route_key=slug_key(business.slug), business_id=business_id,
                                    business_slug=business.slug))
        _audit(scoped, business_id=business_id, event_type="website.published",
               target_type="website_version", target_id=str(row.id),
               details={"version": row.version, "superseded": [o.version for o in previous]})
        session.flush()
        base = site_base_url(session, settings, business_id=business_id, slug=business.slug)
    return {"version_id": str(row.id), "version": row.version, "url": base,
            "superseded_versions": [o.version for o in previous]}


# --- Domains ---------------------------------------------------------------------

def propose_domain(session: Session, settings: Settings, *, business_id: UUID, hostname: str,
                   make_primary: bool, owner_id: str) -> tuple[BusinessDomain, Approval]:
    from app.websites.domains import normalize_hostname

    host = normalize_hostname(hostname, settings)
    try:
        with business_scope(session, business_id) as scoped:
            # Hostnames are globally unique; a removed/rejected row in THIS business is reused.
            existing = session.execute(
                scoped.select(BusinessDomain).where(BusinessDomain.hostname == host)
            ).scalar_one_or_none()
            if existing is not None and existing.status in ("pending_approval", "active"):
                raise WebsiteError(f"{host} is already {existing.status.replace('_', ' ')}.")
            if session.get(WebsiteRoute, host_key(host)) is not None:
                raise WebsiteError(f"{host} is already attached to a business.")
            row = existing or BusinessDomain(business_id=business_id, hostname=host, created_at=_now(),
                                             check_detail={})
            row.status = "pending_approval"
            row.is_primary = False
            row.check_status = "unchecked"
            if existing is None:
                scoped.add(row)
            session.flush()
            approval = Approval(
                business_id=business_id, task_id=None, action_type=ATTACH_DOMAIN_ACTION,
                summary=(f"ATTACH DOMAIN {host}" + (" as the primary site address" if make_primary else "")
                         + ". Approving routes this hostname to the business website. DNS must point "
                         "at the app (see the Websites page) before it works."),
                payload={"domain_id": str(row.id), "hostname": host, "make_primary": bool(make_primary)},
                status="pending", requested_by="owner",
                idempotency_key=f"attach-domain:{row.id}:{_now().isoformat()}",
                execution_status="not_executed", created_at=_now(),
            )
            scoped.add(approval)
            session.flush()
            row.approval_id = approval.id
            _audit(scoped, business_id=business_id, event_type="approval.requested", target_type="approval",
                   target_id=str(approval.id), details={"action_type": ATTACH_DOMAIN_ACTION, "hostname": host},
                   actor_type="owner", actor_id=owner_id)
            session.commit()
            return row, approval
    except Exception:
        session.rollback()
        raise


def execute_attach_domain(session: Session, settings: Settings, approval: Approval) -> dict[str, Any]:
    domain_id = UUID(str(approval.payload.get("domain_id")))
    business_id = approval.business_id
    with business_scope(session, business_id) as scoped:
        row = scoped.get(BusinessDomain, domain_id)
        if row is None:
            raise WebsiteError("Domain not found.")
        if row.status == "active" and row.approval_id == approval.id:
            return {"domain_id": str(row.id), "hostname": row.hostname, "already_active": True}
        if row.status != "pending_approval" or row.approval_id != approval.id:
            raise WebsiteError(f"Domain is {row.status}, not pending for this approval.")
        business = _business(session, business_id)
        if business is None:
            raise WebsiteError("Business not found.")
        route = session.get(WebsiteRoute, host_key(row.hostname))
        if route is not None and route.business_id != business_id:
            raise WebsiteError(f"{row.hostname} is attached to another business.")
        others = session.execute(
            scoped.select(BusinessDomain).where(BusinessDomain.status == "active",
                                                BusinessDomain.id != row.id)
        ).scalars().all()
        make_primary = bool(approval.payload.get("make_primary")) or not any(o.is_primary for o in others)
        if make_primary:
            for o in others:
                o.is_primary = False
        row.status = "active"
        row.is_primary = make_primary
        if route is None:
            scoped.add(WebsiteRoute(route_key=host_key(row.hostname), business_id=business_id,
                                    business_slug=business.slug))
        _audit(scoped, business_id=business_id, event_type="website.domain_attached",
               target_type="business_domain", target_id=str(row.id),
               details={"hostname": row.hostname, "is_primary": make_primary})
    return {"domain_id": str(row.id), "hostname": row.hostname, "is_primary": make_primary}


def remove_domain(session: Session, *, business_id: UUID, domain_id: UUID, owner_id: str) -> BusinessDomain:
    """Detaching a domain only reduces exposure, so it needs no approval."""
    try:
        with business_scope(session, business_id) as scoped:
            row = scoped.get(BusinessDomain, domain_id)
            if row is None:
                raise WebsiteError("Domain not found.")
            if row.status == "removed":
                return row
            route = session.get(WebsiteRoute, host_key(row.hostname))
            if route is not None and route.business_id == business_id:
                session.delete(route)
            was_pending = row.status == "pending_approval"
            row.status = "removed"
            row.is_primary = False
            if was_pending and row.approval_id is not None:
                pending = scoped.get(Approval, row.approval_id)
                if pending is not None and pending.status == "pending":
                    pending.status = "expired"
                    pending.decided_at = _now()
            _audit(scoped, business_id=business_id, event_type="website.domain_removed",
                   target_type="business_domain", target_id=str(row.id),
                   details={"hostname": row.hostname}, actor_type="owner", actor_id=owner_id)
            session.commit()
            return row
    except Exception:
        session.rollback()
        raise


def on_rejected(session: Session, approval: Approval) -> None:
    """Rejecting a website approval: version -> draft (live version unchanged); domain -> rejected."""
    if approval.action_type not in (PUBLISH_WEBSITE_ACTION, ATTACH_DOMAIN_ACTION):
        return
    with business_scope(session, approval.business_id) as scoped:
        if approval.action_type == PUBLISH_WEBSITE_ACTION:
            row = scoped.get(WebsiteVersion, UUID(str(approval.payload.get("version_id"))))
            if row is not None and row.status == "pending" and row.approval_id == approval.id:
                row.status = "draft"
                _audit(scoped, business_id=approval.business_id, event_type="website.version_rejected",
                       target_type="website_version", target_id=str(row.id), details={"version": row.version})
        else:
            row = scoped.get(BusinessDomain, UUID(str(approval.payload.get("domain_id"))))
            if row is not None and row.status == "pending_approval" and row.approval_id == approval.id:
                row.status = "rejected"
        session.commit()


WEBSITE_EXECUTORS = {
    PUBLISH_WEBSITE_ACTION: execute_publish_website,
    ATTACH_DOMAIN_ACTION: execute_attach_domain,
}


# --- Public resolution --------------------------------------------------------------

def primary_live_host(session: Session, business_id: UUID) -> str | None:
    """The primary domain, but only once its HTTPS check passed (never send buyers to a dead host)."""
    with business_scope(session, business_id) as scoped:
        row = session.execute(
            scoped.select(BusinessDomain).where(BusinessDomain.status == "active",
                                                BusinessDomain.is_primary.is_(True))
        ).scalars().first()
    return row.hostname if row is not None and row.check_status == "live" else None


def site_base_url(session: Session, settings: Settings, *, business_id: UUID, slug: str) -> str:
    host = primary_live_host(session, business_id)
    if host:
        return f"https://{host}"
    return f"{settings.public_base_url or ''}/s/{slug}"


def live_site_base(session: Session, settings: Settings, business_id: UUID) -> str | None:
    """Canonical base of the business's live site, or None when it has no live site."""
    with business_scope(session, business_id) as scoped:
        live = session.execute(
            scoped.select(WebsiteVersion).where(WebsiteVersion.status == "live").limit(1)
        ).first()
        business = _business(session, business_id) if live is not None else None
    if business is None:
        return None
    return site_base_url(session, settings, business_id=business_id, slug=business.slug)


@dataclass
class Site:
    business: Business
    version: WebsiteVersion
    canonical_base: str


def resolve_site(session: Session, settings: Settings, business_slug: str) -> Site | None:
    route = session.get(WebsiteRoute, slug_key(business_slug))
    if route is None:
        return None
    with business_scope(session, route.business_id) as scoped:
        business = _business(session, route.business_id)
        version = session.execute(
            scoped.select(WebsiteVersion).where(WebsiteVersion.status == "live")
        ).scalars().first()
    if business is None or version is None:
        return None
    base = site_base_url(session, settings, business_id=business.id, slug=business.slug)
    return Site(business=business, version=version, canonical_base=base)


def slug_for_host(session: Session, hostname: str) -> str | None:
    route = session.get(WebsiteRoute, host_key(hostname))
    return route.business_slug if route is not None else None


# --- Website Agent tasks -----------------------------------------------------------

def queue_website_task(session: Session, settings: Settings, *, business_id: UUID, title: str,
                       description: str, actor_type: str, actor_id: str) -> Task:
    """Queue a root Website Agent task (initial build or owner-requested redesign)."""
    now = _now()
    try:
        with business_scope(session, business_id) as scoped:
            business = _business(session, business_id)
            if business is None:
                raise WebsiteError("Business not found.")
            if business.status != "active":
                raise WebsiteError(f"Business is {business.status}; website work is paused.")
            open_task = session.execute(
                scoped.select(Task).where(Task.assigned_agent == WEBSITE_ROLE,
                                             Task.status.in_(OPEN_TASK_STATUSES))
            ).first()
            if open_task is not None:
                raise WebsiteError("A website task is already open for this business.")
            today = session.execute(
                select(func.count()).select_from(Task).where(
                    Task.business_id == business_id, Task.assigned_agent == WEBSITE_ROLE,
                    Task.created_at >= now - timedelta(days=1),
                )
            ).scalar_one()
            if today >= settings.max_website_tasks_per_business_per_day:
                raise WebsiteError(
                    f"Website task limit reached ({settings.max_website_tasks_per_business_per_day} per day)."
                )
            task = Task(
                business_id=business_id, title=title[:200], description=description,
                task_type=WEBSITE_ROLE, status="queued", assigned_agent=WEBSITE_ROLE,
                max_turns=settings.default_task_max_turns,
                timeout_seconds=settings.default_task_timeout_seconds,
                retry_limit=2, retry_count=0, priority=60, workflow_depth=0,
                created_at=now, updated_at=now,
            )
            scoped.add(task)
            session.flush()
            _audit(scoped, business_id=business_id, event_type="website.task_queued", target_type="task",
                   target_id=str(task.id), details={"title": task.title}, actor_type=actor_type,
                   actor_id=actor_id)
            session.commit()
            return task
    except Exception:
        session.rollback()
        raise


def maybe_queue_initial_website_task(session: Session, settings: Settings, *, business_id: UUID) -> Task | None:
    """Portfolio Manager rule: once the first product is live, build the business's website."""
    with business_scope(session, business_id) as scoped:
        has_version = session.execute(scoped.select(WebsiteVersion).limit(1)).first() is not None
        any_task = session.execute(
            scoped.select(Task).where(Task.assigned_agent == WEBSITE_ROLE).limit(1)
        ).first() is not None
    if has_version or any_task:
        return None
    try:
        return queue_website_task(
            session, settings, business_id=business_id,
            title="Build the business website",
            description=("The first product is live. Design the business's complete website (brand, home, "
                         "about, contact and legal template pages, SEO) from the real business data and live "
                         "listings. Publishing waits for owner approval."),
            actor_type="system", actor_id="agent:portfolio_manager",
        )
    except WebsiteError as exc:
        log.info("Initial website task not queued for %s: %s", business_id, exc)
        return None


def validate_agent_spec(raw: Any) -> dict[str, Any]:
    """Validate + sanitise the agent's spec; returns the normalised JSON to store."""
    return validate_spec(raw).model_dump(mode="json")


__all__ = [
    "ATTACH_DOMAIN_ACTION", "PUBLISH_WEBSITE_ACTION", "WEBSITE_EXECUTORS", "Site", "WebsiteError",
    "WebsiteSpecError", "add_pending_version", "execute_attach_domain", "execute_publish_website",
    "live_site_base", "maybe_queue_initial_website_task", "on_rejected", "propose_domain",
    "propose_existing_version", "publish_summary", "queue_website_task", "remove_domain", "resolve_site",
    "site_base_url", "slug_for_host", "validate_agent_spec",
]
