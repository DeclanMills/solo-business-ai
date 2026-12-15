"""Extensible deliverables generator registry.

Future business types (other spreadsheets, PDFs, HTML guides, micro-SaaS
specs, content packs) register new generators here by ``generator_key``
without changing the database schema, runtime, or API.
"""

from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass(frozen=True)
class GeneratedFile:
    variant: str
    title: str
    file_name: str
    mime_type: str
    content_bytes: bytes
    metadata: dict[str, Any] = field(default_factory=dict)


class DeliverableGenerator(Protocol):
    key: str
    label: str
    description: str

    def generate(self, context: dict[str, Any]) -> list[GeneratedFile]: ...

    def validate(self, generated: GeneratedFile) -> dict[str, Any]: ...


class UnknownGeneratorError(ValueError):
    """Raised when an unknown deliverable generator_key is requested."""


class DeliverableGeneratorRegistry:
    def __init__(self) -> None:
        self._generators: dict[str, DeliverableGenerator] = {}

    def register(self, generator: DeliverableGenerator) -> None:
        self._generators[generator.key] = generator

    def get(self, key: str) -> DeliverableGenerator:
        gen = self._generators.get(key)
        if gen is None:
            available = ", ".join(sorted(self._generators.keys()))
            raise UnknownGeneratorError(
                f"Unknown deliverable generator '{key}'. Available: {available}"
            )
        return gen

    def list_generators(self) -> list[dict[str, str]]:
        return [
            {
                "key": g.key,
                "label": g.label,
                "description": g.description,
            }
            for g in self._generators.values()
        ]


def get_default_registry() -> DeliverableGeneratorRegistry:
    from app.deliverables.generators.excel_job_manager import (
        ExcelJobManagerGenerator,
    )

    from app.deliverables.generators.html_landing_page import HtmlLandingPageGenerator
    from app.deliverables.generators.marketing_assets import MarketingAssetsGenerator
    from app.deliverables.generators.pdf_document import PdfDocumentGenerator
    from app.deliverables.generators.spreadsheet_builder import SpreadsheetBuilderGenerator

    registry = DeliverableGeneratorRegistry()
    registry.register(ExcelJobManagerGenerator())
    registry.register(MarketingAssetsGenerator())
    registry.register(PdfDocumentGenerator())
    registry.register(HtmlLandingPageGenerator())
    registry.register(SpreadsheetBuilderGenerator())
    return registry
