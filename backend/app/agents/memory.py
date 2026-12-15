"""Business-scoped persistent memory (Milestone 8).

Agents write a short, factual memory entry after every successful run so later
agents (and the Portfolio Manager) can see prior findings and decisions for the
SAME business only. Entries are never shared across businesses.
"""

from datetime import datetime, timezone
from uuid import UUID

from sqlalchemy.orm import Session

from app.db.models import AuditLog, BusinessMemory
from app.db.scope import business_scope

MEMORY_CONTENT_LIMIT = 4000
CONTEXT_MEMORY_ITEMS = 5
CONTEXT_MEMORY_CHARS = 600

ROLE_TO_CATEGORY = {
    "research": "research_finding",
    "portfolio_manager": "portfolio_decision",
    "product": "product_decision",
    "marketing": "marketing_asset",
    "finance": "finance_report",
    "growth": "growth_proposal",
}


def record_memory(
    session: Session,
    *,
    business_id: UUID,
    source_agent_role: str,
    title: str,
    content: str,
    source_task_id: UUID | None = None,
    category: str | None = None,
) -> BusinessMemory:
    now = datetime.now(timezone.utc)
    with business_scope(session, business_id) as scoped:
        entry = BusinessMemory(
            business_id=business_id,
            source_task_id=source_task_id,
            source_agent_role=source_agent_role,
            category=category or ROLE_TO_CATEGORY.get(source_agent_role, "owner_note"),
            title=title[:200],
            content=content[:MEMORY_CONTENT_LIMIT],
            created_at=now,
        )
        scoped.add(entry)
        session.flush()
        scoped.add(
            AuditLog(
                business_id=business_id,
                actor_type="agent" if source_agent_role != "owner" else "owner",
                actor_id=f"agent:{source_agent_role}",
                event_type="business_memory.recorded",
                target_type="business_memory",
                target_id=str(entry.id),
                details={"category": entry.category, "source_task_id": str(source_task_id) if source_task_id else None},
                created_at=now,
            )
        )
        session.commit()
        # Re-enter the scope: it is transaction-local and ends at commit (RLS).
        with business_scope(session, business_id):
            session.refresh(entry)
    return entry


def list_memory(
    session: Session, *, business_id: UUID, limit: int = 50
) -> list[BusinessMemory]:
    with business_scope(session, business_id) as scoped:
        return list(
            session.execute(
                scoped.select(BusinessMemory)
                .order_by(BusinessMemory.created_at.desc())
                .limit(limit)
            )
            .scalars()
            .all()
        )


def recent_memory_for_context(scoped, session: Session) -> list[dict[str, str]]:
    """Compact recent memory for prompts (caller must already be in business_scope)."""
    rows = session.execute(
        scoped.select(BusinessMemory)
        .order_by(BusinessMemory.created_at.desc())
        .limit(CONTEXT_MEMORY_ITEMS)
    ).scalars().all()
    return [
        {
            "category": r.category,
            "title": r.title,
            "summary": r.content[:CONTEXT_MEMORY_CHARS],
        }
        for r in rows
    ]
