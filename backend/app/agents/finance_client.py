"""Deterministic Finance Agent "model client" (Milestone 9).

Implements the ``AgentModelClient`` protocol so finance tasks reuse every
runtime guard (emergency stop, pause, audit, memory) — but it never calls an
LLM. The output is rendered purely from the real finance report that the
runtime already placed in ``business_context["finance_report"]``.
"""

from decimal import Decimal

from app.agents.models import TurnRequest, TurnResult

FINANCE_PROVIDER = "deterministic"
FINANCE_MODEL = "finance-report-v1"


def render_finance_context_text(business_name: str, report: dict | None) -> str:
    if not report:
        return f"Finance report for {business_name}: no finance data available."
    lines = [
        f"Finance report for {business_name} — {report.get('period')} "
        "(deterministic, computed from the ledger; no AI model used)."
    ]
    month = report.get("actual_this_month") or []
    if not month:
        lines.append("- Actual this month: no revenue or expense entries recorded.")
    for row in month:
        margin = f", net margin {row['net_margin_pct']}%" if row.get("net_margin_pct") is not None else ""
        lines.append(
            f"- Actual {row['currency']} this month: revenue {row['revenue']}, "
            f"expenses {row['expenses']}, net {row['net']}{margin}."
        )
    for row in report.get("actual_all_time") or []:
        lines.append(
            f"- Actual {row['currency']} all time: revenue {row['revenue']}, "
            f"expenses {row['expenses']}, net {row['net']}."
        )
    used = report.get("monthly_ai_budget_used_pct")
    budget = f" ({used}% of monthly AI budget)" if used is not None else ""
    lines.append(
        f"- Estimated AI usage this month (separate from actuals): "
        f"${report.get('estimated_ai_usage_this_month_usd')} USD{budget}."
    )
    ratio = report.get("ai_spend_to_revenue_pct")
    lines.append(
        f"- AI spend to revenue: {ratio}%." if ratio is not None else "- AI spend to revenue: unavailable."
    )
    for alert in report.get("alerts") or []:
        lines.append(f"- ALERT {alert}")
    return "\n".join(lines)


class DeterministicFinanceClient:
    provider: str = FINANCE_PROVIDER

    def run_turn(self, request: TurnRequest) -> TurnResult:
        biz_name = request.business_context.get("business_name") or "Business"
        text = render_finance_context_text(biz_name, request.business_context.get("finance_report"))
        return TurnResult(
            provider=self.provider,
            model=FINANCE_MODEL,
            input_tokens=0,
            output_tokens=0,
            estimated_cost_usd=Decimal("0.000000"),
            output_text=text,
            done=True,
        )
