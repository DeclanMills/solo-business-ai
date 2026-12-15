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
_PDF_KEYWORDS = ("pdf", "guide", "ebook", "e-book", "manual", "checklist")
_LANDING_KEYWORDS = ("landing page", "sales page", "waitlist")
_SHEET_KEYWORDS = ("tracker", "planner", "calendar", "calculator")


def _mock_assignment_block(task_title: str) -> str:
    base = task_title.replace("Evaluate & assign:", "").strip() or "Opportunity"
    if base.lower().startswith("growth proposals"):
        payload = {
            "decision": "proceed",
            "rationale": "[OFFLINE MOCK] Deterministic plan: validate demand before building a v2.",
            "assignments": [
                {
                    "role": "research",
                    "title": f"Validate demand: {base}"[:200],
                    "description": "Research whether buyers want the proposed v2 / bundle and at what price.",
                    "priority": 55,
                    "depends_on": None,
                }
            ],
        }
        return "```task_assignments\n" + json.dumps(payload, indent=2) + "\n```"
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


def _mock_growth_output(biz_name: str, request: TurnRequest) -> str:
    finance = request.business_context.get("finance_report") or {}
    deliverables = request.business_context.get("deliverables") or []
    has_revenue = any(
        row.get("revenue") not in (None, "0.00") for row in finance.get("actual_all_time") or []
    )
    approved = [d["title"] for d in deliverables if d.get("approval_status") == "approved"]
    proposals = []
    if not has_revenue:
        proposals.append(
            {
                "type": "research_request",
                "title": "Validate demand before building more",
                "rationale": "No actual revenue is recorded yet, so a v2 would be guesswork.",
                "evidence": "finance_report shows no revenue entries.",
                "priority": 60,
            }
        )
    else:
        proposals.append(
            {
                "type": "product_v2",
                "title": "Improve the best-selling product",
                "rationale": "Focus on the product that already earns revenue.",
                "evidence": f"Actual all-time figures: {finance.get('actual_all_time')}",
                "priority": 65,
            }
        )
    if len(approved) >= 2:
        proposals.append(
            {
                "type": "bundle",
                "title": "Bundle approved deliverables",
                "rationale": "Several approved files could be sold together at a higher price.",
                "evidence": "Approved deliverables: " + ", ".join(approved[:5]),
                "priority": 50,
            }
        )
    payload = {
        "summary": (
            "[OFFLINE MOCK] Revenue recorded; focus on what sells."
            if has_revenue
            else "[OFFLINE MOCK] No actual revenue recorded yet."
        ),
        "proposals": proposals,
    }
    return (
        "[OFFLINE MOCK — no live LLM call performed]\n"
        f"Growth review for {biz_name}: '{request.task_title}'.\n"
        "- Based only on the real finance report, deliverables and memory in the context.\n\n"
        "```growth_proposals\n" + json.dumps(payload, indent=2) + "\n```"
    )


def _mock_website_spec(request: TurnRequest) -> dict:
    """Deterministic site spec built ONLY from the real business context."""
    ctx = request.business_context
    name = (ctx.get("business_name") or "Business")[:80]
    description = ctx.get("business_description") or ""
    listings = ctx.get("live_listings") or []
    titles = [str(item.get("title")) for item in listings if item.get("title")][:5]
    seed = sum(ord(c) for c in name)
    palettes = [("#1f4b99", "#f2a541"), ("#2d6a4f", "#e76f51"), ("#5b3a8c", "#2a9d8f"), ("#9b2226", "#0a9396")]
    primary, accent = palettes[seed % len(palettes)]
    sections = [
        {
            "heading": "What we offer",
            "body": description or f"[OFFLINE MOCK] Practical products from {name}.",
            "bullets": titles,
        },
        {
            "heading": "How it works",
            "body": "Choose a product, pay securely with Stripe, and get your files by email straight away.",
            "bullets": [],
        },
    ]
    legal_note = "[OFFLINE MOCK TEMPLATE] Plain-language draft for owner review."
    return {
        "brand": {
            "display_name": name,
            "tagline": (description[:150] if description else f"Products from {name}"),
            "logo_text": name[:40],
            "logo_mark": name[:1].upper(),
            "primary_color": primary,
            "accent_color": accent,
            "theme": "light",
            "font_pairing": "modern_sans",
            "tone": "clear and practical",
        },
        "home": {
            "hero_headline": name[:120],
            "hero_subheadline": (description or "[OFFLINE MOCK] Switch AGENT_PROVIDER=openai for real copy.")[:300],
            "cta_text": "See the products",
            "sections": sections,
        },
        "about": {
            "heading": f"About {name}"[:120],
            "body": description or f"[OFFLINE MOCK] {name} is an independent online business.",
        },
        "contact_intro": "Questions about an order? Get in touch and we will reply as soon as we can.",
        "legal": {
            "refunds": {"heading": "Refund policy", "body": f"{legal_note}\nDescribe when buyers can ask for a refund."},
            "terms": {"heading": "Terms of sale", "body": f"{legal_note}\nDescribe what the buyer receives and how."},
            "privacy": {"heading": "Privacy policy", "body": f"{legal_note}\nDescribe what data is collected at checkout."},
        },
        "seo": {"meta_description": (description or f"Products from {name}")[:160], "keywords": titles[:10]},
    }


def _mock_product_deliverable(
    text: str, task_title: str, biz_name: str, currency: str
) -> DeliverableRequest | None:
    title = (task_title.replace("Build product:", "").strip() or biz_name)[:120]
    if any(kw in text for kw in _LANDING_KEYWORDS):
        return DeliverableRequest(
            generator_key="html_landing_page",
            title=title,
            context={
                "title": title,
                "headline": title,
                "subheadline": f"[OFFLINE MOCK DRAFT] from {biz_name}",
                "description": "[OFFLINE MOCK] Placeholder page copy. Switch AGENT_PROVIDER=openai for real copy.",
                "benefits": ["Clear benefit statement", "What is included", "Who it is for"],
                "features": [{"title": "Feature", "description": "[OFFLINE MOCK] Feature description."}],
                "faq": [{"question": "What do I get?", "answer": "[OFFLINE MOCK] Answer."}],
                "cta_text": "Get started",
                "cta_url": "#",
                "currency": currency,
            },
        )
    if any(kw in text for kw in _PDF_KEYWORDS):
        return DeliverableRequest(
            generator_key="pdf_document",
            title=title,
            context={
                "title": title,
                "subtitle": "[OFFLINE MOCK DRAFT]",
                "author": biz_name,
                "document_type": "guide",
                "sections": [
                    {
                        "heading": "Getting started",
                        "paragraphs": ["[OFFLINE MOCK] Placeholder guide content."],
                        "bullets": ["Step one", "Step two", "Step three"],
                    },
                    {
                        "heading": "Next steps",
                        "paragraphs": ["[OFFLINE MOCK] Replace with real content before selling."],
                    },
                ],
            },
        )
    if any(kw in text for kw in _SHEET_KEYWORDS):
        return DeliverableRequest(
            generator_key="spreadsheet_builder",
            title=title,
            context={
                "title": title,
                "description": "[OFFLINE MOCK] Generic tracker template.",
                "currency": currency,
                "sheets": [
                    {
                        "name": "Tracker",
                        "columns": [
                            {"header": "Item", "type": "text"},
                            {"header": "Date", "type": "date"},
                            {"header": "Status", "type": "choice", "options": ["To do", "Doing", "Done"]},
                            {"header": "Quantity", "type": "number"},
                            {"header": "Unit price", "type": "currency"},
                            {"header": "Total", "type": "formula", "formula": "=D{row}*E{row}"},
                        ],
                        "rows": [["Example item", "2026-01-15", "To do", 2, 9.5]],
                        "blank_rows": 50,
                        "totals": True,
                    }
                ],
            },
        )
    return None


class OfflineMockModelClient:
    provider: str = "mock"

    def run_turn(self, request: TurnRequest) -> TurnResult:
        biz_name = request.business_context.get("business_name") or "Business"
        currency = request.business_context.get("business_currency") or "GBP"
        text_to_check = f"{request.task_title} {request.task_description or ''}".lower()
        needs_approval = request.agent_role != "website" and any(
            kw in text_to_check for kw in _APPROVAL_TRIGGER_KEYWORDS
        )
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
        elif request.agent_role == "growth":
            output = _mock_growth_output(biz_name, request)
        elif request.agent_role == "website":
            spec = _mock_website_spec(request)
            output = (
                "[OFFLINE MOCK — no live LLM call performed]\n"
                f"Website design for {biz_name}: '{request.task_title}'.\n"
                "- Built only from the real business details and live listings in the context.\n\n"
                "```website_spec\n" + json.dumps(spec, indent=2) + "\n```"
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

        if request.agent_role == "product" and deliverable_req is None:
            deliverable_req = _mock_product_deliverable(text_to_check, request.task_title, biz_name, currency)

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
            website_spec=_mock_website_spec(request) if request.agent_role == "website" else None,
        )
