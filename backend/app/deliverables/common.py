"""Shared helpers for deliverable generators and their automated QA checks."""

import re
from typing import Any

UNVERIFIABLE_CLAIMS = (
    "5-star",
    "★★★★★",
    "best-selling",
    "bestseller",
    "#1 ",
    "guaranteed results",
    "guaranteed income",
    "thousands of happy customers",
)
PLACEHOLDER_MARKERS = ("lorem ipsum", "todo:", "tbd:", "{{", "}}")


class DeliverableSpecError(ValueError):
    """Raised when a generator context is invalid (bad structure or unsafe content)."""


class QAReport:
    """Collects named pass/fail checks into the standard validation report shape."""

    def __init__(self) -> None:
        self.checks: list[dict[str, Any]] = []
        self.manual: list[str] = []

    def add(self, name: str, passed: bool, detail: str) -> None:
        self.checks.append({"name": name, "passed": bool(passed), "detail": detail})

    def result(self) -> dict[str, Any]:
        report: dict[str, Any] = {
            "passed": bool(self.checks) and all(c["passed"] for c in self.checks),
            "checks": self.checks,
        }
        if self.manual:
            report["manual_checks_required"] = self.manual
        return report


def find_unverifiable_claims(text: str) -> list[str]:
    lowered = text.lower()
    return [p.strip() for p in UNVERIFIABLE_CLAIMS if p in lowered]


def find_placeholders(text: str) -> list[str]:
    lowered = text.lower()
    return [p for p in PLACEHOLDER_MARKERS if p in lowered]


def clean_str(value: Any, limit: int) -> str:
    return str(value if value is not None else "").strip()[:limit]


def clean_str_list(value: Any, *, limit: int, item_limit: int) -> list[str]:
    if isinstance(value, str):
        value = [part for part in value.split("\n") if part.strip()]
    if not isinstance(value, list):
        return []
    out: list[str] = []
    for item in value:
        text = clean_str(item, item_limit)
        if text:
            out.append(text)
        if len(out) >= limit:
            break
    return out


def slugify(value: str, fallback: str = "deliverable") -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", value.lower()).strip("_")[:60]
    return slug or fallback
