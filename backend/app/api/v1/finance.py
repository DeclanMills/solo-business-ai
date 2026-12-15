"""Actual finance ledger and estimated AI usage rollup endpoints."""

from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy.orm import Session

from app.api.deps import get_app_settings, get_db
from app.auth.owner import Owner, require_owner
from app.auth.permissions import BusinessContext, require_business_access, require_not_archived
from app.config import Settings
from app.services import finance as finance_service
from app.services import finance_agent
from app.services.finance import FinanceReferenceNotFoundError

router = APIRouter(tags=["finance"])

EntryType = Literal["revenue", "expense"]
EntrySource = Literal["manual", "import"]
CurrencyCode = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=3, max_length=3, pattern=r"^[A-Za-z]{3}$")
]
PositiveMoney = Annotated[
    Decimal, Field(gt=Decimal("0.00"), max_digits=14, decimal_places=2)
]
EstimatedCostUSD = Annotated[
    Decimal, Field(ge=Decimal("0.000000"), max_digits=12, decimal_places=6)
]


class FinancialEntryCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    entry_type: EntryType
    amount: PositiveMoney
    currency: CurrencyCode = "GBP"
    category: Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=100)]
    occurred_at: datetime
    description: str | None = Field(default=None, max_length=2000)
    product_id: UUID | None = None
    source: EntrySource = "manual"


class FinancialEntryResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    business_id: UUID
    product_id: UUID | None
    entry_type: str
    amount: Decimal
    currency: str
    category: str
    description: str | None
    occurred_at: datetime
    source: str
    created_at: datetime


class FinanceSummaryResponse(BaseModel):
    business_id: UUID
    entry_count: int
    revenue_by_currency: dict[str, Decimal]
    expense_by_currency: dict[str, Decimal]
    net_by_currency: dict[str, Decimal]


class AIUsageCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=64)]
    model: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    estimated_cost_usd: EstimatedCostUSD
    task_id: UUID | None = None
    trace_id: str | None = Field(default=None, max_length=255)


class AIUsageResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    business_id: UUID
    task_id: UUID | None
    provider: str
    model: str
    input_tokens: int
    output_tokens: int
    estimated_cost_usd: Decimal
    trace_id: str | None
    recorded_at: datetime


class ModelUsageRollupResponse(BaseModel):
    provider: str
    model: str
    record_count: int
    total_input_tokens: int
    total_output_tokens: int
    total_estimated_cost_usd: Decimal


class AIUsageRollupResponse(BaseModel):
    business_id: UUID | None
    record_count: int
    total_input_tokens: int
    total_output_tokens: int
    total_estimated_cost_usd: Decimal
    by_model: list[ModelUsageRollupResponse]


def _rollup_response(rollup: finance_service.AIUsageRollup) -> AIUsageRollupResponse:
    return AIUsageRollupResponse(
        business_id=rollup.business_id,
        record_count=rollup.record_count,
        total_input_tokens=rollup.total_input_tokens,
        total_output_tokens=rollup.total_output_tokens,
        total_estimated_cost_usd=rollup.total_estimated_cost_usd,
        by_model=[
            ModelUsageRollupResponse(
                provider=m.provider,
                model=m.model,
                record_count=m.record_count,
                total_input_tokens=m.total_input_tokens,
                total_output_tokens=m.total_output_tokens,
                total_estimated_cost_usd=m.total_estimated_cost_usd,
            )
            for m in rollup.by_model
        ],
    )


@router.post(
    "/businesses/{business_id}/finance/entries",
    response_model=FinancialEntryResponse,
    status_code=status.HTTP_201_CREATED,
)
def record_financial_entry(
    body: FinancialEntryCreate,
    ctx: BusinessContext = Depends(require_not_archived),
    db: Session = Depends(get_db),
) -> FinancialEntryResponse:
    try:
        entry = finance_service.record_financial_entry(
            db,
            business_id=ctx.business_id,
            owner=ctx.owner,
            entry_type=body.entry_type,
            amount=body.amount,
            currency=body.currency,
            category=body.category,
            occurred_at=body.occurred_at,
            description=body.description,
            product_id=body.product_id,
            source=body.source,
        )
    except FinanceReferenceNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from None
    return FinancialEntryResponse.model_validate(entry)


@router.get(
    "/businesses/{business_id}/finance/entries",
    response_model=list[FinancialEntryResponse],
)
def list_financial_entries(
    entry_type: EntryType | None = Query(default=None),
    currency: str | None = Query(default=None, min_length=3, max_length=3),
    ctx: BusinessContext = Depends(require_business_access),
    db: Session = Depends(get_db),
) -> list[FinancialEntryResponse]:
    rows = finance_service.list_financial_entries(
        db, business_id=ctx.business_id, entry_type=entry_type, currency=currency
    )
    return [FinancialEntryResponse.model_validate(r) for r in rows]


@router.get(
    "/businesses/{business_id}/finance/summary",
    response_model=FinanceSummaryResponse,
)
def get_finance_summary(
    ctx: BusinessContext = Depends(require_business_access),
    db: Session = Depends(get_db),
) -> FinanceSummaryResponse:
    summary = finance_service.get_business_finance_summary(db, business_id=ctx.business_id)
    return FinanceSummaryResponse(
        business_id=summary.business_id,
        entry_count=summary.entry_count,
        revenue_by_currency=summary.revenue_by_currency,
        expense_by_currency=summary.expense_by_currency,
        net_by_currency=summary.net_by_currency,
    )


@router.post(
    "/businesses/{business_id}/ai-usage",
    response_model=AIUsageResponse,
    status_code=status.HTTP_201_CREATED,
)
def record_ai_usage(
    body: AIUsageCreate,
    ctx: BusinessContext = Depends(require_not_archived),
    db: Session = Depends(get_db),
) -> AIUsageResponse:
    try:
        row = finance_service.record_ai_usage_cost(
            db,
            business_id=ctx.business_id,
            owner=ctx.owner,
            provider=body.provider,
            model=body.model,
            input_tokens=body.input_tokens,
            output_tokens=body.output_tokens,
            estimated_cost_usd=body.estimated_cost_usd,
            task_id=body.task_id,
            trace_id=body.trace_id,
        )
    except FinanceReferenceNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from None
    return AIUsageResponse.model_validate(row)


@router.get(
    "/businesses/{business_id}/ai-usage/rollup",
    response_model=AIUsageRollupResponse,
)
def get_business_ai_usage_rollup(
    ctx: BusinessContext = Depends(require_business_access),
    db: Session = Depends(get_db),
) -> AIUsageRollupResponse:
    rollup = finance_service.get_business_ai_usage_rollup(db, business_id=ctx.business_id)
    return _rollup_response(rollup)


@router.get("/portfolio/ai-usage/rollup", response_model=AIUsageRollupResponse)
def get_portfolio_ai_usage_rollup(
    owner: Owner = Depends(require_owner),
    db: Session = Depends(get_db),
) -> AIUsageRollupResponse:
    rollup = finance_service.get_portfolio_ai_usage_rollup(db, owner=owner)
    return _rollup_response(rollup)


# --- Deterministic Finance Agent reports (Milestone 9) ----------------------

MonthParam = Query(default=None, pattern=r"^\d{4}-(0[1-9]|1[0-2])$", description="YYYY-MM (UTC); default current month")


@router.get("/businesses/{business_id}/finance/report")
def get_business_finance_report(
    month: str | None = MonthParam,
    ctx: BusinessContext = Depends(require_business_access),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> dict:
    """Exact Decimal P&L per currency, margins, estimated AI spend and budget alerts.

    Actual ledger figures and estimated AI usage are reported in separate sections.
    """
    try:
        return finance_agent.build_business_finance_report(
            db, settings, business_id=ctx.business_id, month=month
        )
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from None


@router.get("/businesses/{business_id}/finance/export.csv")
def export_business_accounting_csv(
    month: str | None = MonthParam,
    ctx: BusinessContext = Depends(require_business_access),
    db: Session = Depends(get_db),
) -> Response:
    """Accounting CSV of ACTUAL ledger entries only (estimated AI costs are excluded)."""
    try:
        filename, text = finance_agent.export_accounting_csv(
            db, business_id=ctx.business_id, month=month
        )
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from None
    return Response(
        content=text.encode("utf-8"),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


@router.get("/portfolio/finance/report")
def get_portfolio_finance_report(
    month: str | None = MonthParam,
    owner: Owner = Depends(require_owner),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> dict:
    """Portfolio-wide deterministic finance report including daily/monthly AI cap alerts."""
    return finance_agent.build_portfolio_finance_report(db, settings, owner=owner, month=month)
