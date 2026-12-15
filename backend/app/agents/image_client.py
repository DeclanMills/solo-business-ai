"""Optional OpenAI Image API client for Marketing preview artwork (Milestone 8).

OFF by default (``OPENAI_IMAGE_GENERATION_ENABLED=false``). Only used when the
owner opts in AND ``AGENT_PROVIDER=openai``. The model name comes from
``OPENAI_MODEL_IMAGE`` (never hardcoded) and each image's estimated cost comes
from ``OPENAI_IMAGE_COST_PER_IMAGE_USD`` so it is recorded in
``ai_usage_costs`` and enforced by task, daily and monthly limits.
"""

import base64
from dataclasses import dataclass
from decimal import Decimal
from typing import Protocol

import httpx

from app.agents.models import ModelConfigurationError
from app.config import Settings


@dataclass(frozen=True)
class GeneratedImage:
    provider: str
    model: str
    png_bytes: bytes
    estimated_cost_usd: Decimal


class ImageClient(Protocol):
    def generate(self, prompt: str) -> GeneratedImage: ...


class OpenAIImageClient:
    provider: str = "openai"

    def __init__(
        self,
        settings: Settings,
        *,
        transport: httpx.BaseTransport | None = None,
        timeout: float = 120.0,
    ) -> None:
        if settings.openai_api_key is None:
            raise ModelConfigurationError("OPENAI_API_KEY is required for image generation.")
        if not settings.openai_model_image:
            raise ModelConfigurationError(
                "OPENAI_MODEL_IMAGE is required when OPENAI_IMAGE_GENERATION_ENABLED=true."
            )
        self._api_key = settings.openai_api_key.get_secret_value()
        self._base_url = settings.openai_base_url.rstrip("/")
        self._model = settings.openai_model_image
        self._cost = settings.openai_image_cost_per_image_usd.quantize(Decimal("0.000001"))
        self._transport = transport
        self._timeout = timeout

    def generate(self, prompt: str) -> GeneratedImage:
        with httpx.Client(timeout=self._timeout, transport=self._transport) as client:
            response = client.post(
                f"{self._base_url}/images/generations",
                headers={
                    "Authorization": f"Bearer {self._api_key}",
                    "Content-Type": "application/json",
                },
                json={"model": self._model, "prompt": prompt[:3000], "n": 1, "size": "1536x1024"},
            )
        if response.status_code >= 400:
            raise RuntimeError(
                f"OpenAI Image API error ({response.status_code}): {response.text[:300]}"
            )
        data = response.json().get("data") or []
        b64 = data[0].get("b64_json") if data and isinstance(data[0], dict) else None
        if not b64:
            raise RuntimeError("OpenAI Image API returned no image data.")
        return GeneratedImage(
            provider=self.provider,
            model=self._model,
            png_bytes=base64.b64decode(b64),
            estimated_cost_usd=self._cost,
        )


def build_image_client(settings: Settings) -> ImageClient | None:
    """Return an image client only when explicitly opted in with the live provider."""
    if not settings.openai_image_generation_enabled or settings.agent_provider != "openai":
        return None
    return OpenAIImageClient(settings)
