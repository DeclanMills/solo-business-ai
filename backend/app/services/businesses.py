"""Business management and owner-level portfolio overview service.

Design rules
------------
* Every operation runs inside ``owner_portfolio_scope(session, owner=owner)``
  and requires an authenticated ``Owner``.
* Creating, updating, or archiving a business writes an append-only
  ``AuditLog`` entry in the same transaction; if the audit insert fails,
  the business change rolls back.
* Businesses are never hard-deleted — archiving sets ``status = 'archived'``
  so all audit logs and financial history remain intact.
* Portfolio financial summaries use exact ``Decimal`` arithmetic, group
  actual revenue/expenses by currency, and keep estimated AI usage costs
  strictly separate from actual financials. Empty portfolios return empty
  lists and exact zeros — never placeholder metrics.
"""

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth.owner import Owner
from app.config import Settings
from app.db.models import (
    AIUsageCost,
    Approval,
    AuditLog,
    Business,
    FinancialEntry,
    Product,
    Task,
)
from app.db.scope import owner_portfolio_scope
from app.services import emergency_stop

MONEY_QUANTUM = Decimal("0.01")
AI_COST_QUANTUM = Decimal("0.000001")
OPEN_TASK_STATUSES = ("queued", "claimed", "running", "awaiting_approval")


class BusinessNotFoundError(LookupError):
    pass


class DuplicateBusinessSlugError(ValueError):
    pass


class BusinessArchivedError(ValueError):
    pass


@dataclass(frozen=True)
class ActualFinancialSummary:
    revenue_by_currency: dict[str, Decimal]
    expense_by_currency: dict[str, Decimal]
    net_by_currency: dict[str, Decimal]


@dataclass(frozen=True)
class BusinessPortfolioItem:
    id: UUID
    name: str
    slug: str
    status: str
    currency: str
    monthly_budget_usd: Decimal | None
    product_count: int
    open_task_count: int
    pending_approval_count: int
    actual_financials: ActualFinancialSummary
    estimated_ai_usage_cost_usd: Decimal


@dataclass(frozen=True)
class PortfolioOverview:
    total_businesses: int
    businesses_by_status: dict[str, int]
    businesses: list[BusinessPortfolioItem]
    portfolio_actual_financials: ActualFinancialSummary
    portfolio_estimated_ai_usage_cost_usd: Decimal
    emergency_stop_active: bool
    agent_execution_enabled: bool
    external_actions_enabled: bool


def _quantize_money(value: Decimal) -> Decimal:
    return value.quantize(MONEY_QUANTUM)


def _quantize_ai_cost(value: Decimal) -> Decimal:
    return value.quantize(AI_COST_QUANTUM)


def _build_actual_summary(
    revenue: dict[str, Decimal], expense: dict[str, Decimal]
) -> ActualFinancialSummary:
    currencies = sorted(set(revenue.keys()) | set(expense.keys()))
    rev_out = {c: _quantize_money(revenue.get(c, Decimal("0.00"))) for c in currencies}
    exp_out = {c: _quantize_money(expense.get(c, Decimal("0.00"))) for c in currencies}
    net_out = {c: _quantize_money(rev_out[c] - exp_out[c]) for c in currencies}
    return ActualFinancialSummary(
        revenue_by_currency=rev_out,
        expense_by_currency=exp_out,
        net_by_currency=net_out,
    )


def create_business(
    session: Session,
    *,
    owner: Owner,
    name: str,
    slug: str,
    description: str | None = None,
    status: str = "draft",
    currency: str = "GBP",
    monthly_budget_usd: Decimal | None = None,
) -> Business:
    now = datetime.now(timezone.utc)
    business = Business(
        name=name,
        slug=slug,
        description=description,
        status=status,
        currency=currency.upper(),
        monthly_budget_usd=(
            _quantize_money(monthly_budget_usd) if monthly_budget_usd is not None else None
        ),
        created_at=now,
        updated_at=now,
    )
    try:
        with owner_portfolio_scope(session, owner=owner):
            existing = session.execute(
                select(Business.id).where(Business.slug == slug)
            ).scalar_one_or_none()
            if existing is not None:
                raise DuplicateBusinessSlugError(f"Business slug '{slug}' already exists.")

            session.add(business)
            session.flush()
            session.add(
                AuditLog(
                    business_id=business.id,
                    actor_type="owner",
                    actor_id=owner.user_id,
                    event_type="business.created",
                    target_type="business",
                    target_id=str(business.id),
                    details={
                        "name": business.name,
                        "slug": business.slug,
                        "status": business.status,
                        "currency": business.currency,
                        "monthly_budget_usd": (
                            str(business.monthly_budget_usd)
                            if business.monthly_budget_usd is not None
                            else None
                        ),
                    },
                    created_at=now,
                )
            )
            session.commit()
    except DuplicateBusinessSlugError:
        session.rollback()
        raise
    except IntegrityError as exc:
        session.rollback()
        orig_msg = str(exc.orig).lower() if exc.orig is not None else ""
        if "unique" in orig_msg and "slug" in orig_msg:
            raise DuplicateBusinessSlugError(f"Business slug '{slug}' already exists.") from exc
        raise
    except Exception:
        session.rollback()
        raise
    return business


def list_businesses(
    session: Session, *, owner: Owner, status: str | None = None
) -> list[Business]:
    with owner_portfolio_scope(session, owner=owner):
        stmt = select(Business).order_by(Business.created_at.asc(), Business.name.asc())
        if status is not None:
            stmt = stmt.where(Business.status == status)
        return list(session.execute(stmt).scalars().all())


def get_business(session: Session, *, owner: Owner, business_id: UUID) -> Business:
    with owner_portfolio_scope(session, owner=owner):
        business = session.execute(
            select(Business).where(Business.id == business_id)
        ).scalar_one_or_none()
        if business is None:
            raise BusinessNotFoundError(f"Business {business_id} not found.")
        return business


def update_business(
    session: Session,
    *,
    owner: Owner,
    business_id: UUID,
    changes: dict,
) -> Business:
    now = datetime.now(timezone.utc)
    try:
        with owner_portfolio_scope(session, owner=owner):
            business = session.execute(
                select(Business).where(Business.id == business_id)
            ).scalar_one_or_none()
            if business is None:
                raise BusinessNotFoundError(f"Business {business_id} not found.")

            previous_status = business.status
            applied: dict[str, object] = {}

            for field in ("name", "description", "status", "currency", "monthly_budget_usd"):
                if field not in changes:
                    continue
                val = changes[field]
                if field == "currency" and val is not None:
                    val = val.upper()
                elif field == "monthly_budget_usd" and val is not None:
                    val = _quantize_money(val)
                setattr(business, field, val)
                applied[field] = str(val) if isinstance(val, Decimal) else val

            business.updated_at = now
            event_type = (
                "business.archived"
                if previous_status != "archived" and business.status == "archived"
                else "business.updated"
            )
            session.add(
                AuditLog(
                    business_id=business.id,
                    actor_type="owner",
                    actor_id=owner.user_id,
                    event_type=event_type,
                    target_type="business",
                    target_id=str(business.id),
                    details={
                        "previous_status": previous_status,
                        "new_status": business.status,
                        "changes": applied,
                    },
                    created_at=now,
                )
            )
            session.commit()
    except BusinessNotFoundError:
        session.rollback()
        raise
    except Exception:
        session.rollback()
        raise
    return business


def pause_business(
    session: Session, *, owner: Owner, business_id: UUID, reason: str
) -> Business:
    return _set_pause_state(session, owner=owner, business_id=business_id, pause=True, reason=reason)


def resume_business(
    session: Session, *, owner: Owner, business_id: UUID, reason: str
) -> Business:
    return _set_pause_state(session, owner=owner, business_id=business_id, pause=False, reason=reason)


def _set_pause_state(
    session: Session, *, owner: Owner, business_id: UUID, pause: bool, reason: str
) -> Business:
    now = datetime.now(timezone.utc)
    try:
        with owner_portfolio_scope(session, owner=owner):
            business = session.execute(
                select(Business).where(Business.id == business_id)
            ).scalar_one_or_none()
            if business is None:
                raise BusinessNotFoundError(f"Business {business_id} not found.")
            if business.status == "archived":
                raise BusinessArchivedError(
                    f"Business '{business.slug}' is archived and cannot be "
                    f"{'paused' if pause else 'resumed'}."
                )

            previous_status = business.status
            business.status = "paused" if pause else "active"
            business.updated_at = now
            session.add(
                AuditLog(
                    business_id=business.id,
                    actor_type="owner",
                    actor_id=owner.user_id,
                    event_type="business.paused" if pause else "business.resumed",
                    target_type="business",
                    target_id=str(business.id),
                    details={
                        "reason": reason,
                        "previous_status": previous_status,
                        "new_status": business.status,
                    },
                    created_at=now,
                )
            )
            session.commit()
    except (BusinessNotFoundError, BusinessArchivedError):
        session.rollback()
        raise
    except Exception:
        session.rollback()
        raise
    return business


def get_portfolio_overview(
    session: Session, *, owner: Owner, settings: Settings
) -> PortfolioOverview:
    """Explicitly authorised owner-level portfolio view across all businesses."""
    with owner_portfolio_scope(session, owner=owner):
        businesses = list(
            session.execute(
                select(Business).order_by(Business.created_at.asc(), Business.name.asc())
            )
            .scalars()
            .all()
        )
        products = list(session.execute(select(Product.business_id)).all())
        tasks = list(session.execute(select(Task.business_id, Task.status)).all())
        approvals = list(session.execute(select(Approval.business_id, Approval.status)).all())
        financial_rows = list(
            session.execute(
                select(
                    FinancialEntry.business_id,
                    FinancialEntry.entry_type,
                    FinancialEntry.currency,
                    FinancialEntry.amount,
                )
            ).all()
        )
        ai_cost_rows = list(
            session.execute(
                select(AIUsageCost.business_id, AIUsageCost.estimated_cost_usd)
            ).all()
        )
        stop_status = emergency_stop.get_status(session)

    product_counts: dict[UUID, int] = defaultdict(int)
    for (bid,) in products:
        product_counts[bid] += 1

    open_task_counts: dict[UUID, int] = defaultdict(int)
    for bid, t_status in tasks:
        if t_status in OPEN_TASK_STATUSES:
            open_task_counts[bid] += 1

    pending_approval_counts: dict[UUID, int] = defaultdict(int)
    for bid, a_status in approvals:
        if a_status == "pending":
            pending_approval_counts[bid] += 1

    rev_by_biz: dict[UUID, dict[str, Decimal]] = defaultdict(lambda: defaultdict(lambda: Decimal("0.00")))
    exp_by_biz: dict[UUID, dict[str, Decimal]] = defaultdict(lambda: defaultdict(lambda: Decimal("0.00")))
    portfolio_rev: dict[str, Decimal] = defaultdict(lambda: Decimal("0.00"))
    portfolio_exp: dict[str, Decimal] = defaultdict(lambda: Decimal("0.00"))

    for bid, entry_type, currency, amount in financial_rows:
        amt = _quantize_money(amount)
        if entry_type == "revenue":
            rev_by_biz[bid][currency] += amt
            portfolio_rev[currency] += amt
        else:
            exp_by_biz[bid][currency] += amt
            portfolio_exp[currency] += amt

    ai_cost_by_biz: dict[UUID, Decimal] = defaultdict(lambda: Decimal("0.000000"))
    portfolio_ai_cost = Decimal("0.000000")
    for bid, est_cost in ai_cost_rows:
        cost = _quantize_ai_cost(est_cost)
        ai_cost_by_biz[bid] += cost
        portfolio_ai_cost += cost

    status_counts = {"draft": 0, "active": 0, "paused": 0, "archived": 0}
    items: list[BusinessPortfolioItem] = []
    for biz in businesses:
        status_counts[biz.status] = status_counts.get(biz.status, 0) + 1
        items.append(
            BusinessPortfolioItem(
                id=biz.id,
                name=biz.name,
                slug=biz.slug,
                status=biz.status,
                currency=biz.currency,
                monthly_budget_usd=biz.monthly_budget_usd,
                product_count=product_counts[biz.id],
                open_task_count=open_task_counts[biz.id],
                pending_approval_count=pending_approval_counts[biz.id],
                actual_financials=_build_actual_summary(
                    rev_by_biz[biz.id], exp_by_biz[biz.id]
                ),
                estimated_ai_usage_cost_usd=_quantize_ai_cost(ai_cost_by_biz[biz.id]),
            )
        )

    return PortfolioOverview(
        total_businesses=len(businesses),
        businesses_by_status=status_counts,
        businesses=items,
        portfolio_actual_financials=_build_actual_summary(portfolio_rev, portfolio_exp),
        portfolio_estimated_ai_usage_cost_usd=_quantize_ai_cost(portfolio_ai_cost),
        emergency_stop_active=stop_status.active,
        agent_execution_enabled=settings.agent_execution_enabled,
        external_actions_enabled=settings.external_actions_enabled,
    )
