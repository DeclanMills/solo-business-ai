"""Live OpenAI Responses API client with built-in web search and exact cost tracking.

- Uses ``/v1/responses`` over ``httpx`` (supports custom ``OPENAI_BASE_URL`` for
  OpenAI-compatible endpoints as well as official OpenAI).
- Enables OpenAI's built-in ``web_search_preview`` tool for the ``research`` role
  when ``OPENAI_WEB_SEARCH_ENABLED=true``.
- Counts every ``web_search_call`` returned in the response and adds
  ``web_search_calls * OPENAI_WEB_SEARCH_COST_PER_CALL_USD`` to the exact
  ``Decimal`` token cost so web-search charges are ALWAYS tracked in
  ``ai_usage_costs`` and enforced by the task's ``cost_limit_usd``.
- Parses optional ``approval_proposal`` fenced JSON blocks into
  ``ProposedApproval`` objects so external actions always route through the
  owner Approval Inbox and never execute directly.
"""

from decimal import Decimal
import json
import re
from typing import Any

import httpx

from app.agents.models import (
    DeliverableRequest,
    ModelConfigurationError,
    ProposedApproval,
    TurnRequest,
    TurnResult,
)
from app.agents.prompts import build_system_prompt, build_user_prompt
from app.config import Settings

_ONE_MILLION = Decimal("1000000")
_COST_QUANTUM = Decimal("0.000001")
_APPROVAL_BLOCK_RE = re.compile(
    r"```approval_proposal\s*(\{.*?\})\s*```",
    re.DOTALL | re.IGNORECASE,
)
_WEBSITE_BLOCK_RE = re.compile(
    r"```website_spec\s*(\{.*?\})\s*```",
    re.DOTALL | re.IGNORECASE,
)
_DELIVERABLE_BLOCK_RE = re.compile(
    r"```deliverable_request\s*(\{.*?\})\s*```",
    re.DOTALL | re.IGNORECASE,
)


def calculate_turn_cost_usd(
    *,
    input_tokens: int,
    output_tokens: int,
    web_search_calls: int,
    input_cost_per_1m_usd: Decimal,
    output_cost_per_1m_usd: Decimal,
    web_search_cost_per_call_usd: Decimal,
) -> Decimal:
    """Exact Decimal cost calculation including both tokens and web-search calls."""
    token_cost = (
        (Decimal(input_tokens) * input_cost_per_1m_usd) / _ONE_MILLION
        + (Decimal(output_tokens) * output_cost_per_1m_usd) / _ONE_MILLION
    )
    search_cost = Decimal(web_search_calls) * web_search_cost_per_call_usd
    return (token_cost + search_cost).quantize(_COST_QUANTUM)


def extract_proposed_approval(
    output_text: str, *, task_id: Any, turn_number: int
) -> ProposedApproval | None:
    match = _APPROVAL_BLOCK_RE.search(output_text)
    if not match:
        return None
    try:
        data = json.loads(match.group(1))
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    action_type = str(data.get("action_type") or "").strip()
    summary = str(data.get("summary") or "").strip()
    if not action_type or not summary:
        return None
    payload = data.get("payload")
    if not isinstance(payload, dict):
        payload = {}
    return ProposedApproval(
        action_type=action_type[:64],
        summary=summary[:1000],
        payload=payload,
        idempotency_key=f"agent-{task_id}-t{turn_number}",
    )


def extract_deliverable_request(output_text: str) -> DeliverableRequest | None:
    match = _DELIVERABLE_BLOCK_RE.search(output_text)
    if not match:
        return None
    try:
        data = json.loads(match.group(1))
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    generator_key = str(data.get("generator_key") or "").strip()
    title = str(data.get("title") or "").strip()
    if not generator_key or not title:
        return None
    context = data.get("context")
    if not isinstance(context, dict):
        context = {}
    return DeliverableRequest(
        generator_key=generator_key[:64],
        title=title[:160],
        context=context,
    )


def extract_website_spec(output_text: str) -> dict[str, Any] | None:
    """Return the raw ``website_spec`` JSON object (validated later), or None."""
    match = _WEBSITE_BLOCK_RE.search(output_text or "")
    if not match:
        return None
    try:
        data = json.loads(match.group(1))
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def _parse_responses_payload(data: dict[str, Any]) -> tuple[str, int, int, int]:
    """Extract (output_text, input_tokens, output_tokens, web_search_calls)."""
    usage = data.get("usage") or {}
    input_tokens = int(usage.get("input_tokens") or 0)
    output_tokens = int(usage.get("output_tokens") or 0)

    output_items = data.get("output") or []
    web_search_calls = 0
    text_chunks: list[str] = []

    for item in output_items:
        if not isinstance(item, dict):
            continue
        item_type = item.get("type")
        if item_type == "web_search_call":
            web_search_calls += 1
        elif item_type == "message":
            for part in item.get("content") or []:
                if isinstance(part, dict) and part.get("type") in ("output_text", "text"):
                    text_val = part.get("text")
                    if isinstance(text_val, str) and text_val:
                        text_chunks.append(text_val)

    output_text = "\n\n".join(text_chunks).strip()
    if not output_text and isinstance(data.get("output_text"), str):
        output_text = data["output_text"].strip()

    return output_text, input_tokens, output_tokens, web_search_calls


class OpenAIResponsesClient:
    provider: str = "openai"

    def __init__(
        self,
        settings: Settings,
        *,
        transport: httpx.BaseTransport | None = None,
        timeout: float | None = None,
    ) -> None:
        if settings.openai_api_key is None:
            raise ModelConfigurationError(
                "OPENAI_API_KEY is required when AGENT_PROVIDER=openai."
            )
        self._api_key = settings.openai_api_key.get_secret_value()
        self._base_url = settings.openai_base_url.rstrip("/")
        self._web_search_enabled = settings.openai_web_search_enabled
        self._web_search_cost = settings.openai_web_search_cost_per_call_usd
        self._input_cost_per_1m = settings.openai_input_cost_per_1m_usd
        self._output_cost_per_1m = settings.openai_output_cost_per_1m_usd
        self._transport = transport
        read_timeout = timeout if timeout is not None else settings.openai_timeout_seconds
        self._timeout = httpx.Timeout(connect=15.0, read=read_timeout, write=30.0, pool=15.0)

    def run_turn(self, request: TurnRequest) -> TurnResult:
        body: dict[str, Any] = {
            "model": request.model,
            "instructions": build_system_prompt(request.agent_role),
            "input": build_user_prompt(request),
        }
        if request.agent_role == "research" and self._web_search_enabled:
            body["tools"] = [{"type": "web_search_preview"}]

        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }

        with httpx.Client(timeout=self._timeout, transport=self._transport) as client:
            response = client.post(
                f"{self._base_url}/responses",
                headers=headers,
                json=body,
            )

        if response.status_code >= 400:
            raise RuntimeError(
                f"OpenAI Responses API error ({response.status_code}): {response.text[:400]}"
            )

        data = response.json()
        output_text, input_tokens, output_tokens, web_search_calls = (
            _parse_responses_payload(data)
        )
        estimated_cost = calculate_turn_cost_usd(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            web_search_calls=web_search_calls,
            input_cost_per_1m_usd=self._input_cost_per_1m,
            output_cost_per_1m_usd=self._output_cost_per_1m,
            web_search_cost_per_call_usd=self._web_search_cost,
        )
        proposed_approval = extract_proposed_approval(
            output_text, task_id=request.task_id, turn_number=request.turn_number
        )
        deliverable_request = extract_deliverable_request(output_text)
        website_spec = (
            extract_website_spec(output_text) if request.agent_role == "website" else None
        )

        return TurnResult(
            provider=self.provider,
            model=str(data.get("model") or request.model),
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            estimated_cost_usd=estimated_cost,
            output_text=output_text,
            done=True,
            proposed_approval=proposed_approval,
            web_search_calls=web_search_calls,
            deliverable_request=deliverable_request,
            website_spec=website_spec,
        )
