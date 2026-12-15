"""Offline mock model client for zero-cost local development and testing.

Produces clearly labeled ``[OFFLINE MOCK]`` structured outputs without any
API key or network access. Never pretends mock output is live web research.
"""

from decimal import Decimal

from app.agents.models import DeliverableRequest, ProposedApproval, TurnRequest, TurnResult

_APPROVAL_TRIGGER_KEYWORDS = ("publish", "launch", "spend", "send email", "deploy")
_EXCEL_DELIVERABLE_KEYWORDS = ("excel", "workbook", "spreadsheet", "job manager")


class OfflineMockModelClient:
    provider: str = "mock"

    def run_turn(self, request: TurnRequest) -> TurnResult:
        biz_name = request.business_context.get("business_name") or "Business"
        currency = request.business_context.get("business_currency") or "GBP"
        text_to_check = f"{request.task_title} {request.task_description or ''}".lower()
        needs_approval = any(kw in text_to_check for kw in _APPROVAL_TRIGGER_KEYWORDS)
        wants_excel = request.agent_role == "product" and any(
            kw in text_to_check for kw in _EXCEL_DELIVERABLE_KEYWORDS
        )

        if request.agent_role == "research":
            output = (
                f"[OFFLINE MOCK — no live web search performed]\n"
                f"Research brief for {biz_name}: '{request.task_title}'.\n"
                "- Target buyers: review local/niche pain points, recurring admin friction, and budget.\n"
                "- Competitor check: switch AGENT_PROVIDER=openai with OPENAI_WEB_SEARCH_ENABLED=true "
                "to gather live competitor pricing and citations.\n"
                "- Suggested next step: draft a concrete product spec and listing via the Product agent."
            )
        elif request.agent_role == "product":
            output = (
                f"[OFFLINE MOCK — no live LLM call performed]\n"
                f"Product & offer draft for {biz_name}: '{request.task_title}'.\n"
                "- Core deliverable outline: structured setup, primary workflow, dashboard/summary, and quick-start guide.\n"
                "- Offer checklist: clear headline, target buyer benefits, transparent one-time or tiered pricing.\n"
                "- Switch AGENT_PROVIDER=openai when ready to generate full copy and detailed specifications."
            )
        else:
            actual_net = request.business_context.get("actual_net_by_currency") or {}
            ai_cost = request.business_context.get("estimated_ai_usage_cost_usd", "0.000000")
            output = (
                f"[OFFLINE MOCK — no live LLM call performed]\n"
                f"Portfolio review for {biz_name}: '{request.task_title}'.\n"
                f"- Actual net financials: {actual_net or 'No actual entries yet'}.\n"
                f"- Estimated AI usage cost (separate): ${ai_cost} USD.\n"
                "- Recommendation: validate one sellable offer and log first real sales before expanding scope."
            )

        proposed = None
        if needs_approval:
            proposed = ProposedApproval(
                action_type="external_action_proposal",
                summary=f"[OFFLINE MOCK] Owner approval required before executing: {request.task_title}",
                payload={
                    "business_id": str(request.business_id),
                    "task_id": str(request.task_id),
                    "agent_role": request.agent_role,
                    "mock": True,
                },
                idempotency_key=f"mock-{request.task_id}-t{request.turn_number}",
            )

        deliverable_req = None
        if wants_excel:
            deliverable_req = DeliverableRequest(
                generator_key="excel_job_manager",
                title="Small Business Job Manager",
                context={"currency": currency, "recommended_price": "24.00"},
            )

        return TurnResult(
            provider=self.provider,
            model=request.model,
            input_tokens=0,
            output_tokens=0,
            estimated_cost_usd=Decimal("0.000000"),
            output_text=output,
            done=True,
            proposed_approval=proposed,
            web_search_calls=0,
            deliverable_request=deliverable_req,
        )
