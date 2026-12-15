"""Provider factory selecting offline mock vs. live OpenAI Responses client."""

from app.agents.finance_client import FINANCE_MODEL
from app.agents.mock_client import OfflineMockModelClient
from app.agents.models import (
    DETERMINISTIC_ROLES,
    AgentModelClient,
    AgentRole,
    resolve_model_for_role,
)
from app.agents.openai_client import OpenAIResponsesClient
from app.config import Settings


def build_model_client(settings: Settings) -> AgentModelClient:
    """Return the configured model client without ever enabling live calls implicitly."""
    if settings.agent_provider == "openai":
        return OpenAIResponsesClient(settings)
    return OfflineMockModelClient()


def resolve_model_for_provider(settings: Settings, role: AgentRole) -> str:
    """Resolve the model name for ``role``.

    In ``openai`` mode, the role's ``OPENAI_MODEL_*`` setting is strictly required.
    In ``mock`` mode, falls back to ``mock-offline`` when no model env var is set
    so local offline testing works with zero OpenAI configuration.
    """
    if role in DETERMINISTIC_ROLES:
        return FINANCE_MODEL
    if settings.agent_provider == "openai":
        return resolve_model_for_role(settings, role)
    try:
        return resolve_model_for_role(settings, role)
    except Exception:
        return f"mock-{role}"
