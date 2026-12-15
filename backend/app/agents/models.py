"""Pluggable LLM model client interface for agent turns.

Model names are NEVER hardcoded — they are resolved from ``Settings``
environment variables (``OPENAI_MODEL_PORTFOLIO_MANAGER``,
``OPENAI_MODEL_RESEARCH``, ``OPENAI_MODEL_PRODUCT``, ``OPENAI_MODEL_MARKETING``,
``OPENAI_MODEL_GROWTH``, ``OPENAI_MODEL_WEBSITE``). The Finance Agent is deterministic and uses no model.
"""

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Literal, Protocol
from uuid import UUID

from app.config import Settings

AgentRole = Literal[
    "portfolio_manager", "research", "product", "marketing", "growth", "finance", "website"
]
AGENT_ROLE_VALUES: tuple[str, ...] = (
    "portfolio_manager",
    "research",
    "product",
    "marketing",
    "growth",
    "finance",
    "website",
)
# Roles that never call an LLM: computed deterministically from the database.
DETERMINISTIC_ROLES: tuple[str, ...] = ("finance",)

_ROLE_TO_SETTING = {
    "portfolio_manager": "openai_model_portfolio_manager",
    "research": "openai_model_research",
    "product": "openai_model_product",
    "marketing": "openai_model_marketing",
    "growth": "openai_model_growth",
    "website": "openai_model_website",
}


class ModelConfigurationError(RuntimeError):
    """Raised when a role's model name or provider credential is missing."""


def resolve_model_for_role(settings: Settings, role: AgentRole) -> str:
    attr = _ROLE_TO_SETTING.get(role)
    if attr is None:
        raise ValueError(f"Unsupported agent role: {role!r}")
    model_name = getattr(settings, attr)
    if not model_name:
        raise ModelConfigurationError(
            f"Model for role '{role}' is not configured ({attr.upper()})."
        )
    return model_name


@dataclass(frozen=True)
class ProposedApproval:
    """Structured external-action request emitted by an agent turn.

    Agents NEVER execute external side effects directly; proposing an approval
    creates a ``pending`` row in ``approvals`` for the owner to review.
    """

    action_type: str
    summary: str
    payload: dict[str, Any] = field(default_factory=dict)
    idempotency_key: str | None = None


@dataclass(frozen=True)
class TurnRequest:
    business_id: UUID
    task_id: UUID
    agent_role: AgentRole
    model: str
    turn_number: int
    task_title: str
    task_description: str | None
    previous_summary: str | None
    business_context: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class DeliverableRequest:
    """Internal tool invocation emitted by an agent to generate product files."""

    generator_key: str
    title: str
    context: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class TurnResult:
    provider: str
    model: str
    input_tokens: int
    output_tokens: int
    estimated_cost_usd: Decimal
    output_text: str
    done: bool = True
    proposed_approval: ProposedApproval | None = None
    web_search_calls: int = 0
    deliverable_request: DeliverableRequest | None = None
    # Website Agent: the raw ``website_spec`` JSON (validated by the platform).
    website_spec: dict[str, Any] | None = None


class AgentModelClient(Protocol):
    provider: str

    def run_turn(self, request: TurnRequest) -> TurnResult: ...
