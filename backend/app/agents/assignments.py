"""Parsing of the Portfolio Manager's ``task_assignments`` decision block.

The Portfolio Manager is the central dispatcher. Its output may end with a
fenced JSON block tagged ``task_assignments`` describing whether to proceed and
which internal tasks to queue for which agent. Parsing is strict: anything
malformed is dropped rather than guessed.
"""

from dataclasses import dataclass, field
import json
import re

ASSIGNABLE_ROLES = ("research", "product", "marketing", "growth", "finance", "website")

_ASSIGNMENTS_BLOCK_RE = re.compile(
    r"```task_assignments\s*(\{.*?\})\s*```",
    re.DOTALL | re.IGNORECASE,
)


@dataclass(frozen=True)
class TaskAssignment:
    role: str
    title: str
    description: str
    priority: int = 50
    depends_on: int | None = None


@dataclass(frozen=True)
class AssignmentDecision:
    decision: str  # "proceed" | "reject"
    rationale: str
    assignments: list[TaskAssignment] = field(default_factory=list)


def _clamp_priority(value: object) -> int:
    try:
        number = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 50
    return max(0, min(100, number))


def extract_assignment_decision(
    output_text: str | None, *, max_assignments: int
) -> AssignmentDecision | None:
    """Return the parsed decision, or ``None`` when no valid block is present."""
    if not output_text:
        return None
    match = _ASSIGNMENTS_BLOCK_RE.search(output_text)
    if not match:
        return None
    try:
        data = json.loads(match.group(1))
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None

    decision = str(data.get("decision") or "").strip().lower()
    if decision not in ("proceed", "reject"):
        return None
    rationale = str(data.get("rationale") or "").strip()[:1000]

    raw_items = data.get("assignments")
    if not isinstance(raw_items, list):
        raw_items = []

    assignments: list[TaskAssignment] = []
    for raw in raw_items[:max_assignments]:
        if not isinstance(raw, dict):
            continue
        role = str(raw.get("role") or "").strip().lower()
        title = str(raw.get("title") or "").strip()
        if role not in ASSIGNABLE_ROLES or len(title) < 2:
            continue
        depends_on = raw.get("depends_on")
        dep_index: int | None = None
        # Only allow references to EARLIER assignments (prevents cycles).
        if isinstance(depends_on, int) and 0 <= depends_on < len(assignments):
            dep_index = depends_on
        assignments.append(
            TaskAssignment(
                role=role,
                title=title[:200],
                description=str(raw.get("description") or "").strip()[:4000],
                priority=_clamp_priority(raw.get("priority", 50)),
                depends_on=dep_index,
            )
        )

    if decision == "reject":
        assignments = []
    return AssignmentDecision(decision=decision, rationale=rationale, assignments=assignments)
