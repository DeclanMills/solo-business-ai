"""Growth Agent proposal parsing (Milestone 9).

The Growth Agent reviews ACTUAL performance (deterministic finance report,
deliverables and business memory) and ends its output with a fenced JSON block
tagged ``growth_proposals``. Proposals never create work directly: the
orchestrator hands them to the Portfolio Manager, which decides what (if
anything) to assign. Parsing is strict; malformed items are dropped.
"""

from dataclasses import dataclass, field
import json
import re

PROPOSAL_TYPES = ("product_v2", "bundle", "research_request", "pricing_change", "pause_or_retire")
MAX_PROPOSALS = 6

_GROWTH_BLOCK_RE = re.compile(r"```growth_proposals\s*(\{.*?\})\s*```", re.DOTALL | re.IGNORECASE)


@dataclass(frozen=True)
class GrowthProposal:
    type: str
    title: str
    rationale: str
    evidence: str
    priority: int = 50


@dataclass(frozen=True)
class GrowthProposals:
    summary: str
    proposals: list[GrowthProposal] = field(default_factory=list)


def extract_growth_proposals(output_text: str | None) -> GrowthProposals | None:
    if not output_text:
        return None
    match = _GROWTH_BLOCK_RE.search(output_text)
    if not match:
        return None
    try:
        data = json.loads(match.group(1))
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    items = data.get("proposals")
    if not isinstance(items, list):
        items = []
    out: list[GrowthProposal] = []
    for raw in items:
        if len(out) >= MAX_PROPOSALS:
            break
        if not isinstance(raw, dict):
            continue
        ptype = str(raw.get("type") or "").strip().lower()
        title = str(raw.get("title") or "").strip()
        if ptype not in PROPOSAL_TYPES or len(title) < 3:
            continue
        try:
            priority = max(0, min(100, int(raw.get("priority", 50))))
        except (TypeError, ValueError):
            priority = 50
        out.append(
            GrowthProposal(
                type=ptype,
                title=title[:200],
                rationale=str(raw.get("rationale") or "").strip()[:1000],
                evidence=str(raw.get("evidence") or "").strip()[:1000],
                priority=priority,
            )
        )
    return GrowthProposals(summary=str(data.get("summary") or "").strip()[:1000], proposals=out)


def render_proposals_for_pm(proposals: GrowthProposals) -> str:
    lines = [f"Growth Agent summary: {proposals.summary or 'n/a'}"]
    for i, p in enumerate(proposals.proposals, start=1):
        lines.append(
            f"{i}. [{p.type}] {p.title} (priority {p.priority})\n"
            f"   Rationale: {p.rationale or 'n/a'}\n"
            f"   Evidence: {p.evidence or 'n/a'}"
        )
    return "\n".join(lines)
