"""Explicitly authorised owner-level portfolio overview endpoint."""

from decimal import Decimal
from uuid import UUID

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.api.deps import get_app_settings, get_db
from app.auth.owner import Owner, require_owner
from app.config import Settings
from app.services import businesses as business_service

router = APIRouter(prefix="/portfolio", tags=["portfolio"])


class ActualFinancialSummaryResponse(BaseModel):
    revenue_by_currency: dict[str, Decimal]
    expense_by_currency: dict[str, Decimal]
    net_by_currency: dict[str, Decimal]


class BusinessPortfolioItemResponse(BaseModel):
    id: UUID
    name: str
    slug: str
    status: str
    currency: str
    monthly_budget_usd: Decimal | None
    product_count: int
    open_task_count: int
    pending_approval_count: int
    actual_financials: ActualFinancialSummaryResponse
    estimated_ai_usage_cost_usd: Decimal


class PortfolioOverviewResponse(BaseModel):
    total_businesses: int
    businesses_by_status: dict[str, int]
    businesses: list[BusinessPortfolioItemResponse]
    portfolio_actual_financials: ActualFinancialSummaryResponse
    portfolio_estimated_ai_usage_cost_usd: Decimal
    emergency_stop_active: bool
    agent_execution_enabled: bool
    external_actions_enabled: bool


@router.get("/overview", response_model=PortfolioOverviewResponse)
def get_portfolio_overview(
    owner: Owner = Depends(require_owner),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> PortfolioOverviewResponse:
    overview = business_service.get_portfolio_overview(db, owner=owner, settings=settings)
    return PortfolioOverviewResponse(
        total_businesses=overview.total_businesses,
        businesses_by_status=overview.businesses_by_status,
        businesses=[
            BusinessPortfolioItemResponse(
                id=item.id,
                name=item.name,
                slug=item.slug,
                status=item.status,
                currency=item.currency,
                monthly_budget_usd=item.monthly_budget_usd,
                product_count=item.product_count,
                open_task_count=item.open_task_count,
                pending_approval_count=item.pending_approval_count,
                actual_financials=ActualFinancialSummaryResponse(
                    revenue_by_currency=item.actual_financials.revenue_by_currency,
                    expense_by_currency=item.actual_financials.expense_by_currency,
                    net_by_currency=item.actual_financials.net_by_currency,
                ),
                estimated_ai_usage_cost_usd=item.estimated_ai_usage_cost_usd,
            )
            for item in overview.businesses
        ],
        portfolio_actual_financials=ActualFinancialSummaryResponse(
            revenue_by_currency=overview.portfolio_actual_financials.revenue_by_currency,
            expense_by_currency=overview.portfolio_actual_financials.expense_by_currency,
            net_by_currency=overview.portfolio_actual_financials.net_by_currency,
        ),
        portfolio_estimated_ai_usage_cost_usd=overview.portfolio_estimated_ai_usage_cost_usd,
        emergency_stop_active=overview.emergency_stop_active,
        agent_execution_enabled=overview.agent_execution_enabled,
        external_actions_enabled=overview.external_actions_enabled,
    )
