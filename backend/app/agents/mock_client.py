"""Offline mock model client for zero-cost local development and testing.

Produces clearly labeled ``[OFFLINE MOCK]`` structured outputs without any
API key or network access. Never pretends mock output is live web research.
"""

from decimal import Decimal
import json

from app.agents.models import DeliverableRequest, ProposedApproval, TurnRequest, TurnResult

_APPROVAL_TRIGGER_KEYWORDS = ("publish", "launch", "spend", "send email", "deploy")
_EXCEL_DELIVERABLE_KEYWORDS = ("excel", "workbook", "spreadsheet", "job manager")
_ASSIGNMENT_KEYWORDS = ("assign", "evaluate research", "dispatch")


def _mock_assignment_block(task_title: str) -> str:
    base = task_title.replace("Evaluate & assign:", "").strip() or "Opportunity"
    payload = {
        "decision": "proceed",
        "rationale": "[OFFLINE MOCK] Deterministic plan: build the product, then market it.",
        "assignments": [
            {
                "role": "product",
                "title": f"Build product: {base}"[:200],
                "description": "Build the product specification and downloadable deliverables.",
                "priority": 70,
                "depends_on": None,
            },
            {
                "role": "marketing",
                "title": f"Market product: {base}"[:200],
                "description": "Write the storefront listing, SEO keywords, promo copy and preview image.",
                "priority": 60,
                "depends_on": 0,
            },
        ],
    }
    return "```task_assignments\n" + json.dumps(payload, indent=2) + "\n```"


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
        elif request.agent_role == "marketing":
            output = (
                f"[OFFLINE MOCK — no live LLM call performed]\n"
                f"Marketing assets for {biz_name}: '{request.task_title}'.\n"
                "- Storefront listing, SEO keyword set, promo copy and a locally rendered preview image "
                "are generated for owner review. Nothing is published automatically."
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
            if any(kw in text_to_check for kw in _ASSIGNMENT_KEYWORDS):
                output += "\n\n" + _mock_assignment_block(request.task_title)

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

        if request.agent_role == "marketing":
            product_title = request.task_title.replace("Market product:", "").strip() or biz_name
            deliverable_req = DeliverableRequest(
                generator_key="marketing_assets",
                title=product_title[:160],
                context={
                    "listing_title": f"{product_title} [OFFLINE MOCK DRAFT]"[:140],
                    "headline": product_title[:80],
                    "subheadline": f"A practical tool from {biz_name}"[:120],
                    "short_description": (
                        "[OFFLINE MOCK] Placeholder listing copy generated without a live model. "
                        "Switch AGENT_PROVIDER=openai for real copy."
                    ),
                    "long_description": (
                        "[OFFLINE MOCK] This draft shows the structure of the storefront listing. "
                        "Replace it with live copy before publishing."
                    ),
                    "bullet_points": [
                        "Clear benefit statement",
                        "What is included",
                        "Who it is for",
                    ],
                    "seo_keywords": ["template", "small business", "planner", "download"],
                    "promo_copy": {
                        "social_post": f"[OFFLINE MOCK] New from {biz_name}: {product_title}.",
                        "email_subject": f"[OFFLINE MOCK] Introducing {product_title}",
                        "email_body": "[OFFLINE MOCK] Short launch email draft.",
                    },
                    "price": "",
                    "currency": currency,
                },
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
