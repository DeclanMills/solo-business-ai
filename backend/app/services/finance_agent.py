"""Deterministic Finance Agent (Milestone 9).

No LLM is involved: every figure is computed with fixed-precision ``Decimal``
arithmetic straight from the database.

Strict separation is kept throughout:

* **Actual** money comes only from ``financial_entries`` (2 dp, per currency).
* **Estimated** AI usage comes only from ``ai_usage_costs`` (6 dp, USD).

The two are never added together. The only place they meet is the
*AI-spend-to-revenue ratio*, which is a comparison, and it is only computed
when the revenue currency is USD or the owner has configured a fixed rate in
``FINANCE_FX_RATES_TO_USD``. Otherwise the ratio is reported as unavailable.
"""

import csv
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from io import StringIO
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.owner import Owner
from app.config import Settings
from app.db.models import AIUsageCost, Business, FinancialEntry, Product
from app.db.scope import business_scope, owner_portfolio_scope

MONEY = Decimal("0.01")
AI_COST = Decimal("0.000001")
PCT = Decimal("0.01")
ZERO_MONEY = Decimal("0.00")
ZERO_COST = Decimal("0.000000")

SEVERITY_ORDER = {"critical": 0, "warning": 1, "info": 2}


def _m(value: Decimal) -> Decimal:
    return Decimal(value).quantize(MONEY, rounding=ROUND_HALF_UP)


def _c(value: Decimal) -> Decimal:
    return Decimal(value).quantize(AI_COST, rounding=ROUND_HALF_UP)


def _pct(numerator: Decimal, denominator: Decimal) -> Decimal | None:
    if denominator == 0:
        return None
    return (Decimal(numerator) * 100 / Decimal(denominator)).quantize(PCT, rounding=ROUND_HALF_UP)


def month_window(now: datetime | None = None, month: str | None = None) -> tuple[datetime, datetime]:
    """Return the [start, end) UTC window for ``month`` (``YYYY-MM``) or the current month."""
    if month:
        try:
            year, mon = (int(x) for x in month.split("-", 1))
            start = datetime(year, mon, 1, tzinfo=timezone.utc)
        except (ValueError, TypeError) as exc:
            raise ValueError("month must be formatted YYYY-MM") from exc
    else:
        now = now or datetime.now(timezone.utc)
        start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    end = start.replace(year=start.year + 1, month=1) if start.month == 12 else start.replace(month=start.month + 1)
    return start, end


@dataclass
class CurrencyPnL:
    currency: str
    revenue: Decimal = ZERO_MONEY
    expenses: Decimal = ZERO_MONEY
    revenue_entries: int = 0
    expense_entries: int = 0
    expenses_by_category: dict[str, Decimal] = field(default_factory=dict)
    revenue_by_product: dict[str, Decimal] = field(default_factory=dict)

    @property
    def net(self) -> Decimal:
        return _m(self.revenue - self.expenses)

    @property
    def net_margin_pct(self) -> Decimal | None:
        return _pct(self.net, self.revenue)

    @property
    def expense_ratio_pct(self) -> Decimal | None:
        return _pct(self.expenses, self.revenue)

    def as_dict(self) -> dict[str, Any]:
        return {
            "currency": self.currency,
            "revenue": str(_m(self.revenue)),
            "expenses": str(_m(self.expenses)),
            "net": str(self.net),
            "net_margin_pct": str(self.net_margin_pct) if self.net_margin_pct is not None else None,
            "expense_ratio_pct": str(self.expense_ratio_pct) if self.expense_ratio_pct is not None else None,
            "revenue_entries": self.revenue_entries,
            "expense_entries": self.expense_entries,
            "expenses_by_category": {k: str(_m(v)) for k, v in sorted(self.expenses_by_category.items())},
            "revenue_by_product": {k: str(_m(v)) for k, v in sorted(self.revenue_by_product.items())},
        }


def _pnl(entries: list[FinancialEntry], product_names: dict[UUID, str]) -> dict[str, CurrencyPnL]:
    out: dict[str, CurrencyPnL] = {}
    for e in entries:
        p = out.setdefault(e.currency, CurrencyPnL(currency=e.currency))
        amt = _m(e.amount)
        if e.entry_type == "revenue":
            p.revenue += amt
            p.revenue_entries += 1
            key = product_names.get(e.product_id, "Unassigned") if e.product_id else "Unassigned"
            p.revenue_by_product[key] = p.revenue_by_product.get(key, ZERO_MONEY) + amt
        else:
            p.expenses += amt
            p.expense_entries += 1
            p.expenses_by_category[e.category] = p.expenses_by_category.get(e.category, ZERO_MONEY) + amt
    return dict(sorted(out.items()))


def _ai_spend(rows: list[AIUsageCost]) -> Decimal:
    return _c(sum((_c(r.estimated_cost_usd) for r in rows), ZERO_COST))


def _ai_ratio(
    pnl: dict[str, CurrencyPnL], ai_spend_usd: Decimal, rates: dict[str, Decimal]
) -> dict[str, Any]:
    """AI spend (USD estimate) as a % of actual revenue converted with owner-supplied rates."""
    if not pnl or all(p.revenue == 0 for p in pnl.values()):
        return {
            "available": False,
            "ratio_pct": None,
            "revenue_usd_equivalent": None,
            "reason": "No actual revenue recorded in this period.",
        }
    missing = sorted(c for c, p in pnl.items() if p.revenue > 0 and c not in rates)
    if missing:
        return {
            "available": False,
            "ratio_pct": None,
            "revenue_usd_equivalent": None,
            "reason": (
                f"No conversion rate for {', '.join(missing)}. Set FINANCE_FX_RATES_TO_USD "
                "(e.g. GBP:1.27) to compare AI spend with revenue."
            ),
        }
    revenue_usd = _m(sum((p.revenue * rates[c] for c, p in pnl.items()), ZERO_MONEY))
    return {
        "available": True,
        "ratio_pct": str(_pct(ai_spend_usd, revenue_usd)),
        "revenue_usd_equivalent": str(revenue_usd),
        "rates_used": {c: str(rates[c]) for c in sorted(pnl) if pnl[c].revenue > 0},
        "reason": None,
    }


def _alerts(
    settings: Settings,
    *,
    business_name: str,
    monthly_budget_usd: Decimal | None,
    ai_month_usd: Decimal,
    pnl_month: dict[str, CurrencyPnL],
    ratio: dict[str, Any],
    portfolio_month_usd: Decimal | None,
    portfolio_today_usd: Decimal | None,
) -> list[dict[str, str]]:
    alerts: list[dict[str, str]] = []

    def add(severity: str, code: str, message: str) -> None:
        alerts.append({"severity": severity, "code": code, "message": message})

    if monthly_budget_usd is not None and monthly_budget_usd > 0:
        used = _pct(ai_month_usd, monthly_budget_usd) or Decimal("0")
        if ai_month_usd >= monthly_budget_usd:
            add(
                "critical",
                "business_ai_budget_reached",
                f"{business_name} has used ${_c(ai_month_usd)} of its ${_m(monthly_budget_usd)} "
                "monthly AI budget; its tasks will not start until next month or the budget is raised.",
            )
        elif used >= settings.finance_budget_warning_pct:
            add(
                "warning",
                "business_ai_budget_high",
                f"{business_name} has used {used}% of its ${_m(monthly_budget_usd)} monthly AI budget.",
            )
    if portfolio_month_usd is not None:
        cap = settings.monthly_ai_cost_limit_usd
        used = _pct(portfolio_month_usd, cap) or Decimal("0")
        if portfolio_month_usd >= cap:
            add("critical", "portfolio_monthly_cap_reached", f"Portfolio monthly AI cap ${_m(cap)} reached.")
        elif used >= settings.finance_budget_warning_pct:
            add("warning", "portfolio_monthly_cap_high", f"Portfolio has used {used}% of its ${_m(cap)} monthly AI cap.")
    if portfolio_today_usd is not None and settings.daily_ai_cost_limit_usd > 0:
        cap = settings.daily_ai_cost_limit_usd
        if portfolio_today_usd >= cap:
            add("critical", "portfolio_daily_cap_reached", f"Portfolio daily AI cap ${_m(cap)} reached today.")
    for cur, p in pnl_month.items():
        if p.net < 0:
            add(
                "warning",
                "net_loss",
                f"Net loss of {cur} {abs(p.net)} this month (revenue {cur} {_m(p.revenue)}, "
                f"expenses {cur} {_m(p.expenses)}).",
            )
    if ratio.get("available") and ratio.get("ratio_pct") is not None:
        r = Decimal(ratio["ratio_pct"])
        if r >= settings.finance_ai_spend_ratio_warning_pct:
            add(
                "warning",
                "ai_spend_ratio_high",
                f"Estimated AI spend is {r}% of revenue this month "
                f"(warning threshold {settings.finance_ai_spend_ratio_warning_pct}%).",
            )
    has_revenue = any(p.revenue > 0 for p in pnl_month.values())
    if ai_month_usd > 0 and not has_revenue:
        add(
            "info",
            "ai_spend_without_revenue",
            f"${_c(ai_month_usd)} estimated AI spend this month with no actual revenue recorded yet.",
        )
    alerts.sort(key=lambda a: SEVERITY_ORDER[a["severity"]])
    return alerts


def _load_business_data(session: Session, business_id: UUID):
    with business_scope(session, business_id) as scoped:
        biz = session.execute(
            select(Business).where(Business.id == business_id)
        ).scalar_one_or_none()
        entries = list(
            session.execute(scoped.select(FinancialEntry).order_by(FinancialEntry.occurred_at.asc()))
            .scalars()
            .all()
        )
        ai_rows = list(session.execute(scoped.select(AIUsageCost)).scalars().all())
        products = {
            p.id: p.name for p in session.execute(scoped.select(Product)).scalars().all()
        }
    return biz, entries, ai_rows, products


def _as_aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _in(dt: datetime, start: datetime, end: datetime) -> bool:
    dt = _as_aware(dt)
    return start <= dt < end


def build_business_finance_report(
    session: Session,
    settings: Settings,
    *,
    business_id: UUID,
    month: str | None = None,
    now: datetime | None = None,
    portfolio_spend: tuple[Decimal, Decimal] | None = None,
) -> dict[str, Any]:
    """Deterministic P&L + AI spend report for one business.

    ``portfolio_spend`` is ``(today_usd, month_usd)`` when the caller has
    owner-level visibility; per-business callers omit it.
    """
    now = now or datetime.now(timezone.utc)
    start, end = month_window(now, month)
    biz, entries, ai_rows, products = _load_business_data(session, business_id)
    if biz is None:
        raise LookupError("Business not found.")

    month_entries = [e for e in entries if _in(e.occurred_at, start, end)]
    month_ai = [r for r in ai_rows if _in(r.recorded_at, start, end)]
    pnl_month = _pnl(month_entries, products)
    pnl_all = _pnl(entries, products)
    ai_month = _ai_spend(month_ai)
    ai_all = _ai_spend(ai_rows)
    rates = settings.fx_rates_to_usd
    ratio_month = _ai_ratio(pnl_month, ai_month, rates)
    ratio_all = _ai_ratio(pnl_all, ai_all, rates)

    is_current_month = start <= now < end
    alerts = _alerts(
        settings,
        business_name=biz.name,
        monthly_budget_usd=biz.monthly_budget_usd if is_current_month else None,
        ai_month_usd=ai_month,
        pnl_month=pnl_month,
        ratio=ratio_month,
        portfolio_month_usd=portfolio_spend[1] if portfolio_spend and is_current_month else None,
        portfolio_today_usd=portfolio_spend[0] if portfolio_spend and is_current_month else None,
    )
    budget = biz.monthly_budget_usd
    return {
        "business_id": str(biz.id),
        "business_name": biz.name,
        "business_currency": biz.currency,
        "generated_at": now.isoformat(),
        "period": {"month": start.strftime("%Y-%m"), "start": start.isoformat(), "end": end.isoformat()},
        "actual": {
            "note": "Actual revenue and expenses from the finance ledger only.",
            "period_by_currency": [p.as_dict() for p in pnl_month.values()],
            "all_time_by_currency": [p.as_dict() for p in pnl_all.values()],
            "period_entry_count": len(month_entries),
            "all_time_entry_count": len(entries),
        },
        "estimated_ai_usage": {
            "note": "Estimated AI model usage in USD. Never mixed into actual figures.",
            "period_usd": str(ai_month),
            "all_time_usd": str(ai_all),
            "period_record_count": len(month_ai),
            "monthly_budget_usd": str(_m(budget)) if budget is not None else None,
            "monthly_budget_remaining_usd": (
                str(_c(max(Decimal("0"), budget - ai_month))) if budget is not None and is_current_month else None
            ),
            "monthly_budget_used_pct": (
                str(_pct(ai_month, budget)) if budget and is_current_month else None
            ),
        },
        "ai_spend_to_revenue": {"period": ratio_month, "all_time": ratio_all},
        "alerts": alerts,
        "has_actual_data": bool(entries),
    }


def build_portfolio_finance_report(
    session: Session, settings: Settings, *, owner: Owner, month: str | None = None, now: datetime | None = None
) -> dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    start, end = month_window(now, month)
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    with owner_portfolio_scope(session, owner=owner):
        biz_ids = list(
            session.execute(
                select(Business.id).where(Business.status != "archived").order_by(Business.name)
            ).scalars()
        )
        ai_rows = list(session.execute(select(AIUsageCost)).scalars().all())
    today_usd = _ai_spend([r for r in ai_rows if _as_aware(r.recorded_at) >= day_start])
    month_usd = _ai_spend([r for r in ai_rows if _in(r.recorded_at, *month_window(now))])
    reports = [
        build_business_finance_report(
            session, settings, business_id=b, month=month, now=now, portfolio_spend=(today_usd, month_usd)
        )
        for b in biz_ids
    ]
    totals: dict[str, CurrencyPnL] = {}
    for r in reports:
        for row in r["actual"]["period_by_currency"]:
            t = totals.setdefault(row["currency"], CurrencyPnL(currency=row["currency"]))
            t.revenue += Decimal(row["revenue"])
            t.expenses += Decimal(row["expenses"])
            t.revenue_entries += row["revenue_entries"]
            t.expense_entries += row["expense_entries"]
    period_ai = _c(sum((Decimal(r["estimated_ai_usage"]["period_usd"]) for r in reports), ZERO_COST))
    portfolio_alerts = []
    seen: set[str] = set()
    for r in reports:
        for a in r["alerts"]:
            if a["code"].startswith("portfolio_"):
                if a["code"] in seen:
                    continue
                seen.add(a["code"])
                portfolio_alerts.append({**a, "business_name": None})
            else:
                portfolio_alerts.append({**a, "business_name": r["business_name"]})
    portfolio_alerts.sort(key=lambda a: SEVERITY_ORDER[a["severity"]])
    return {
        "generated_at": now.isoformat(),
        "period": {"month": start.strftime("%Y-%m"), "start": start.isoformat(), "end": end.isoformat()},
        "actual_period_totals_by_currency": [t.as_dict() for t in sorted(totals.values(), key=lambda t: t.currency)],
        "estimated_ai_usage": {
            "period_usd": str(period_ai),
            "today_usd": str(today_usd),
            "daily_cap_usd": str(_m(settings.daily_ai_cost_limit_usd)),
            "monthly_cap_usd": str(_m(settings.monthly_ai_cost_limit_usd)),
        },
        "ai_spend_to_revenue": _ai_ratio(dict(totals), period_ai, settings.fx_rates_to_usd),
        "alerts": portfolio_alerts,
        "businesses": reports,
    }


def compact_report_for_context(report: dict[str, Any]) -> dict[str, Any]:
    """Small, prompt-friendly view of a business report (real numbers only)."""
    return {
        "period": report["period"]["month"],
        "actual_this_month": [
            {k: row[k] for k in ("currency", "revenue", "expenses", "net", "net_margin_pct")}
            for row in report["actual"]["period_by_currency"]
        ],
        "actual_all_time": [
            {k: row[k] for k in ("currency", "revenue", "expenses", "net", "net_margin_pct", "revenue_by_product")}
            for row in report["actual"]["all_time_by_currency"]
        ],
        "estimated_ai_usage_this_month_usd": report["estimated_ai_usage"]["period_usd"],
        "monthly_ai_budget_used_pct": report["estimated_ai_usage"]["monthly_budget_used_pct"],
        "ai_spend_to_revenue_pct": report["ai_spend_to_revenue"]["period"]["ratio_pct"],
        "alerts": [f"[{a['severity']}] {a['message']}" for a in report["alerts"]],
        "has_actual_data": report["has_actual_data"],
    }


def render_report_text(report: dict[str, Any]) -> str:
    """Plain-text summary for memory entries and agent run output."""
    lines = [f"Finance report for {report['business_name']} — {report['period']['month']} (deterministic)."]
    period = report["actual"]["period_by_currency"]
    if not period:
        lines.append("- Actual: no revenue or expense entries recorded this month.")
    for row in period:
        margin = f", net margin {row['net_margin_pct']}%" if row["net_margin_pct"] is not None else ""
        lines.append(
            f"- Actual {row['currency']}: revenue {row['revenue']}, expenses {row['expenses']}, "
            f"net {row['net']}{margin}."
        )
    ai = report["estimated_ai_usage"]
    budget = f" of ${ai['monthly_budget_usd']} budget" if ai["monthly_budget_usd"] else ""
    lines.append(f"- Estimated AI usage this month (separate): ${ai['period_usd']} USD{budget}.")
    ratio = report["ai_spend_to_revenue"]["period"]
    if ratio["available"]:
        lines.append(f"- AI spend to revenue: {ratio['ratio_pct']}%.")
    else:
        lines.append(f"- AI spend to revenue: unavailable ({ratio['reason']})")
    for a in report["alerts"]:
        lines.append(f"- ALERT [{a['severity']}]: {a['message']}")
    return "\n".join(lines)


_CSV_DANGEROUS = ("=", "+", "-", "@", "\t", "\r")


def _csv_safe(value: Any) -> str:
    text = "" if value is None else str(value)
    if text and text[0] in _CSV_DANGEROUS:
        # Neutralise spreadsheet formula injection (amounts are always positive).
        return "'" + text
    return text


ACCOUNTING_CSV_HEADER = [
    "date",
    "entry_type",
    "category",
    "description",
    "product",
    "amount",
    "currency",
    "signed_amount",
    "source",
    "entry_id",
]


def export_accounting_csv(
    session: Session, *, business_id: UUID, month: str | None = None
) -> tuple[str, str]:
    """Return ``(filename, csv_text)`` of ACTUAL ledger entries only (no AI estimates)."""
    biz, entries, _ai, products = _load_business_data(session, business_id)
    if biz is None:
        raise LookupError("Business not found.")
    if month:
        start, end = month_window(month=month)
        entries = [e for e in entries if _in(e.occurred_at, start, end)]
        suffix = month
    else:
        suffix = "all"
    buf = StringIO()
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerow(ACCOUNTING_CSV_HEADER)
    for e in entries:
        amt = _m(e.amount)
        signed = amt if e.entry_type == "revenue" else -amt
        writer.writerow(
            [
                _as_aware(e.occurred_at).date().isoformat(),
                e.entry_type,
                _csv_safe(e.category),
                _csv_safe(e.description or ""),
                _csv_safe(products.get(e.product_id, "") if e.product_id else ""),
                str(amt),
                e.currency,
                str(signed),
                e.source,
                str(e.id),
            ]
        )
    return f"{biz.slug}_accounting_{suffix}.csv", buf.getvalue()
