"""Actual finance ledger and estimated AI usage rollup services.

Strict separation
-----------------
* ``financial_entries`` holds ACTUAL revenue and expenses only (2-decimal fixed precision).
* ``ai_usage_costs`` holds ESTIMATED AI model usage costs only (6-decimal fixed precision).
Neither service ever mixes the two.
"""

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.owner import Owner
from app.db.models import AIUsageCost, AuditLog, FinancialEntry, Product, Task
from app.db.scope import business_scope, owner_portfolio_scope

MONEY_QUANTUM = Decimal("0.01")
AI_COST_QUANTUM = Decimal("0.000001")


class FinanceReferenceNotFoundError(LookupError):
    pass


@dataclass(frozen=True)
class FinanceLedgerSummary:
    business_id: UUID
    entry_count: int
    revenue_by_currency: dict[str, Decimal]
    expense_by_currency: dict[str, Decimal]
    net_by_currency: dict[str, Decimal]


@dataclass(frozen=True)
class ModelUsageRollup:
    provider: str
    model: str
    record_count: int
    total_input_tokens: int
    total_output_tokens: int
    total_estimated_cost_usd: Decimal


@dataclass(frozen=True)
class AIUsageRollup:
    business_id: UUID | None
    record_count: int
    total_input_tokens: int
    total_output_tokens: int
    total_estimated_cost_usd: Decimal
    by_model: list[ModelUsageRollup]


def _q_money(value: Decimal) -> Decimal:
    return value.quantize(MONEY_QUANTUM)


def _q_cost(value: Decimal) -> Decimal:
    return value.quantize(AI_COST_QUANTUM)


# --- Actual Finance Ledger --------------------------------------------------


def record_financial_entry(
    session: Session,
    *,
    business_id: UUID,
    owner: Owner,
    entry_type: str,
    amount: Decimal,
    currency: str,
    category: str,
    occurred_at: datetime,
    description: str | None = None,
    product_id: UUID | None = None,
    source: str = "manual",
) -> FinancialEntry:
    now = datetime.now(timezone.utc)
    try:
        with business_scope(session, business_id) as scoped:
            if product_id is not None and scoped.get(Product, product_id) is None:
                raise FinanceReferenceNotFoundError("Product not found in this business.")

            entry = FinancialEntry(
                business_id=business_id,
                product_id=product_id,
                entry_type=entry_type,
                amount=_q_money(amount),
                currency=currency.upper(),
                category=category,
                description=description,
                occurred_at=occurred_at,
                source=source,
                created_at=now,
            )
            scoped.add(entry)
            session.flush()
            scoped.add(
                AuditLog(
                    business_id=business_id,
                    actor_type="owner",
                    actor_id=owner.user_id,
                    event_type="finance.entry_recorded",
                    target_type="financial_entry",
                    target_id=str(entry.id),
                    details={
                        "entry_type": entry.entry_type,
                        "amount": str(entry.amount),
                        "currency": entry.currency,
                        "category": entry.category,
                    },
                    created_at=now,
                )
            )
            session.commit()
    except FinanceReferenceNotFoundError:
        session.rollback()
        raise
    except Exception:
        session.rollback()
        raise
    return entry


def list_financial_entries(
    session: Session,
    *,
    business_id: UUID,
    entry_type: str | None = None,
    currency: str | None = None,
) -> list[FinancialEntry]:
    with business_scope(session, business_id) as scoped:
        stmt = scoped.select(FinancialEntry).order_by(FinancialEntry.occurred_at.desc())
        if entry_type is not None:
            stmt = stmt.where(FinancialEntry.entry_type == entry_type)
        if currency is not None:
            stmt = stmt.where(FinancialEntry.currency == currency.upper())
        return list(session.execute(stmt).scalars().all())


def get_business_finance_summary(
    session: Session, *, business_id: UUID
) -> FinanceLedgerSummary:
    entries = list_financial_entries(session, business_id=business_id)
    rev: dict[str, Decimal] = defaultdict(lambda: Decimal("0.00"))
    exp: dict[str, Decimal] = defaultdict(lambda: Decimal("0.00"))

    for entry in entries:
        amt = _q_money(entry.amount)
        if entry.entry_type == "revenue":
            rev[entry.currency] += amt
        else:
            exp[entry.currency] += amt

    currencies = sorted(set(rev.keys()) | set(exp.keys()))
    rev_out = {c: _q_money(rev.get(c, Decimal("0.00"))) for c in currencies}
    exp_out = {c: _q_money(exp.get(c, Decimal("0.00"))) for c in currencies}
    net_out = {c: _q_money(rev_out[c] - exp_out[c]) for c in currencies}
    return FinanceLedgerSummary(
        business_id=business_id,
        entry_count=len(entries),
        revenue_by_currency=rev_out,
        expense_by_currency=exp_out,
        net_by_currency=net_out,
    )


# --- Estimated AI Usage Rollups ---------------------------------------------


def record_ai_usage_cost(
    session: Session,
    *,
    business_id: UUID,
    owner: Owner,
    provider: str,
    model: str,
    input_tokens: int,
    output_tokens: int,
    estimated_cost_usd: Decimal,
    task_id: UUID | None = None,
    trace_id: str | None = None,
) -> AIUsageCost:
    now = datetime.now(timezone.utc)
    try:
        with business_scope(session, business_id) as scoped:
            if task_id is not None and scoped.get(Task, task_id) is None:
                raise FinanceReferenceNotFoundError("Task not found in this business.")

            row = AIUsageCost(
                business_id=business_id,
                task_id=task_id,
                provider=provider,
                model=model,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                estimated_cost_usd=_q_cost(estimated_cost_usd),
                trace_id=trace_id,
                recorded_at=now,
            )
            scoped.add(row)
            session.flush()
            scoped.add(
                AuditLog(
                    business_id=business_id,
                    actor_type="owner",
                    actor_id=owner.user_id,
                    event_type="ai_usage.recorded",
                    target_type="ai_usage_cost",
                    target_id=str(row.id),
                    details={
                        "provider": row.provider,
                        "model": row.model,
                        "estimated_cost_usd": str(row.estimated_cost_usd),
                    },
                    created_at=now,
                )
            )
            session.commit()
    except FinanceReferenceNotFoundError:
        session.rollback()
        raise
    except Exception:
        session.rollback()
        raise
    return row


def _aggregate_ai_usage(rows: list[AIUsageCost], *, business_id: UUID | None) -> AIUsageRollup:
    total_in = 0
    total_out = 0
    total_cost = Decimal("0.000000")
    buckets: dict[tuple[str, str], list[AIUsageCost]] = defaultdict(list)

    for r in rows:
        total_in += r.input_tokens
        total_out += r.output_tokens
        total_cost += _q_cost(r.estimated_cost_usd)
        buckets[(r.provider, r.model)].append(r)

    by_model = [
        ModelUsageRollup(
            provider=provider,
            model=model,
            record_count=len(group),
            total_input_tokens=sum(x.input_tokens for x in group),
            total_output_tokens=sum(x.output_tokens for x in group),
            total_estimated_cost_usd=_q_cost(
                sum((_q_cost(x.estimated_cost_usd) for x in group), Decimal("0.000000"))
            ),
        )
        for (provider, model), group in sorted(buckets.items())
    ]

    return AIUsageRollup(
        business_id=business_id,
        record_count=len(rows),
        total_input_tokens=total_in,
        total_output_tokens=total_out,
        total_estimated_cost_usd=_q_cost(total_cost),
        by_model=by_model,
    )


def get_business_ai_usage_rollup(session: Session, *, business_id: UUID) -> AIUsageRollup:
    with business_scope(session, business_id) as scoped:
        rows = list(
            session.execute(scoped.select(AIUsageCost).order_by(AIUsageCost.recorded_at.desc()))
            .scalars()
            .all()
        )
    return _aggregate_ai_usage(rows, business_id=business_id)


def get_portfolio_ai_usage_rollup(session: Session, *, owner: Owner) -> AIUsageRollup:
    with owner_portfolio_scope(session, owner=owner):
        rows = list(
            session.execute(select(AIUsageCost).order_by(AIUsageCost.recorded_at.desc()))
            .scalars()
            .all()
        )
    return _aggregate_ai_usage(rows, business_id=None)
