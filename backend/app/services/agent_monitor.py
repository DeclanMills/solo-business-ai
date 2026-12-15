"""Read-only AI agent monitoring (owner-level).

Builds one snapshot of every agent, ordered by rank in the chain of command,
from real database rows only (tasks, agent runs, approvals). No figures are
estimated or invented: an agent with no runs shows zeros and ``None``.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.agents.factory import resolve_model_for_provider
from app.agents.models import DETERMINISTIC_ROLES, ModelConfigurationError
from app.agents.orchestrator import get_spend_status, resolve_task_role
from app.auth.owner import Owner
from app.config import Settings
from app.db.models import AgentRun, Approval, Business, Task
from app.db.scope import owner_portfolio_scope
from app.services import emergency_stop


@dataclass(frozen=True)
class AgentProfile:
    rank: int
    role: str
    title: str
    reports_to: str | None
    responsibility: str


# Chain of command. The Portfolio Manager is the only dispatcher; everyone else
# reports to it. Order = rank shown on the dashboard.
AGENT_HIERARCHY: tuple[AgentProfile, ...] = (
    AgentProfile(1, "portfolio_manager", "Portfolio Manager", None,
                 "Evaluates findings and proposals, ranks opportunities, and assigns all work."),
    AgentProfile(2, "finance", "Finance Agent", "portfolio_manager",
                 "Computes actual P&L, margins, AI spend and budget alerts (deterministic, no AI cost)."),
    AgentProfile(3, "growth", "Growth Agent", "portfolio_manager",
                 "Reviews real performance and proposes v2s, bundles, pricing and research."),
    AgentProfile(4, "research", "Research Agent", "portfolio_manager",
                 "Market, competitor, pricing and hands-off supplier/fulfillment research."),
    AgentProfile(5, "product", "Product Agent", "portfolio_manager",
                 "Turns approved plans into sellable deliverables and fulfillment blueprints."),
    AgentProfile(6, "marketing", "Marketing Agent", "portfolio_manager",
                 "Listings, SEO, promo copy and preview images; paid ads only via approval."),
    AgentProfile(7, "website", "Website Agent", "portfolio_manager",
                 "Designs each business's own website (brand, pages, SEO); publishing via approval."),
)

ACTIVE_TASK_STATUSES = ("claimed", "running")
SUCCESS_RUN_STATUSES = ("completed", "awaiting_approval")
SUMMARY_CHARS = 400


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _duration_s(run: AgentRun) -> float | None:
    start, end = _aware(run.started_at), _aware(run.finished_at)
    if start is None or end is None:
        return None
    return max(0.0, (end - start).total_seconds())


def _model_label(settings: Settings, role: str) -> tuple[str, str]:
    """Return ``(provider, model)`` the role would use right now."""
    if role in DETERMINISTIC_ROLES:
        return "deterministic", resolve_model_for_provider(settings, role)  # type: ignore[arg-type]
    try:
        return settings.agent_provider, resolve_model_for_provider(settings, role)  # type: ignore[arg-type]
    except ModelConfigurationError:
        return settings.agent_provider, "NOT CONFIGURED"


def _run_dict(run: AgentRun, biz_names: dict, task_titles: dict) -> dict[str, Any]:
    summary = run.output_summary or ""
    return {
        "run_id": str(run.id),
        "agent_role": run.agent_role,
        "business_name": biz_names.get(run.business_id),
        "task_title": task_titles.get(run.task_id),
        "status": run.status,
        "provider": run.provider,
        "model": run.model,
        "started_at": _aware(run.started_at).isoformat() if run.started_at else None,
        "finished_at": _aware(run.finished_at).isoformat() if run.finished_at else None,
        "duration_seconds": _duration_s(run),
        "turns_used": run.turns_used,
        "input_tokens": run.total_input_tokens,
        "output_tokens": run.total_output_tokens,
        "estimated_cost_usd": str(run.total_estimated_cost_usd),
        "summary": summary[:SUMMARY_CHARS] + ("…" if len(summary) > SUMMARY_CHARS else ""),
        "error_message": run.error_message,
    }


def build_agent_overview(
    session: Session, settings: Settings, *, owner: Owner, now: datetime | None = None
) -> dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    day_ago = now - timedelta(hours=24)
    week_ago = now - timedelta(days=7)
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    month_start = day_start.replace(day=1)
    window_start = min(week_ago, month_start)

    with owner_portfolio_scope(session, owner=owner):
        biz_rows = session.execute(select(Business.id, Business.name, Business.status)).all()
        open_tasks = list(
            session.execute(
                select(Task).where(
                    Task.status.in_(("queued", "claimed", "running", "awaiting_approval"))
                )
            ).scalars()
        )
        runs = list(
            session.execute(
                select(AgentRun)
                .where(AgentRun.started_at >= window_start)
                .order_by(AgentRun.started_at.desc())
            ).scalars()
        )
        latest_run_any = session.execute(
            select(AgentRun).order_by(AgentRun.started_at.desc()).limit(1)
        ).scalar_one_or_none()
        pending_approvals = session.execute(
            select(func.count()).select_from(Approval).where(Approval.status == "pending")
        ).scalar_one()
        task_ids = {r.task_id for r in runs} | {t.id for t in open_tasks}
        task_titles = (
            dict(session.execute(select(Task.id, Task.title).where(Task.id.in_(task_ids))).all())
            if task_ids
            else {}
        )
        # Latest run per role, even if it is older than the stats window.
        last_by_role: dict[str, AgentRun] = {}
        for profile in AGENT_HIERARCHY:
            row = session.execute(
                select(AgentRun)
                .where(AgentRun.agent_role == profile.role)
                .order_by(AgentRun.started_at.desc())
                .limit(1)
            ).scalar_one_or_none()
            if row is not None:
                last_by_role[profile.role] = row
                task_titles.setdefault(row.task_id, None)
        missing = [tid for tid, title in task_titles.items() if title is None]
        if missing:
            task_titles.update(
                dict(session.execute(select(Task.id, Task.title).where(Task.id.in_(missing))).all())
            )

    biz_names = {b.id: b.name for b in biz_rows}
    stop = emergency_stop.get_status(session)
    spend = get_spend_status(session, settings, owner=owner, now=now)

    agents: list[dict[str, Any]] = []
    for profile in AGENT_HIERARCHY:
        role = profile.role
        role_tasks = [t for t in open_tasks if resolve_task_role(t) == role]
        active = [t for t in role_tasks if t.status in ACTIVE_TASK_STATUSES]
        waiting = [t for t in role_tasks if t.status == "awaiting_approval"]
        queued = [t for t in role_tasks if t.status == "queued"]
        role_runs = [r for r in runs if r.agent_role == role]
        runs_7d = [r for r in role_runs if _aware(r.started_at) >= week_ago]
        finished_7d = [r for r in runs_7d if r.status != "running"]
        ok_7d = [r for r in finished_7d if r.status in SUCCESS_RUN_STATUSES]
        failed_7d = [r for r in finished_7d if r.status not in SUCCESS_RUN_STATUSES]
        durations = [d for d in (_duration_s(r) for r in finished_7d) if d is not None]

        if stop.active:
            state = "stopped"
        elif active:
            state = "working"
        elif waiting:
            state = "awaiting_approval"
        elif queued:
            state = "queued"
        else:
            state = "idle"

        provider, model = _model_label(settings, role)
        last = last_by_role.get(role)
        agents.append(
            {
                "rank": profile.rank,
                "role": role,
                "title": profile.title,
                "reports_to": profile.reports_to,
                "responsibility": profile.responsibility,
                "provider": provider,
                "model": model,
                "state": state,
                "current_tasks": [
                    {
                        "task_id": str(t.id),
                        "title": t.title,
                        "status": t.status,
                        "business_name": biz_names.get(t.business_id),
                        "priority": t.priority,
                    }
                    for t in sorted(active + waiting, key=lambda t: -t.priority)[:5]
                ],
                "queued_count": len(queued),
                "awaiting_approval_count": len(waiting),
                "active_count": len(active),
                "runs_24h": sum(1 for r in role_runs if _aware(r.started_at) >= day_ago),
                "runs_7d": len(runs_7d),
                "completed_7d": len(ok_7d),
                "failed_7d": len(failed_7d),
                "success_rate_7d_pct": (
                    str((Decimal(len(ok_7d)) * 100 / len(finished_7d)).quantize(Decimal("0.1")))
                    if finished_7d
                    else None
                ),
                "avg_duration_seconds_7d": (
                    round(sum(durations) / len(durations), 1) if durations else None
                ),
                "avg_turns_7d": (
                    round(sum(r.turns_used for r in finished_7d) / len(finished_7d), 2)
                    if finished_7d
                    else None
                ),
                "input_tokens_7d": sum(r.total_input_tokens for r in runs_7d),
                "output_tokens_7d": sum(r.total_output_tokens for r in runs_7d),
                "estimated_cost_today_usd": str(
                    sum(
                        (r.total_estimated_cost_usd for r in role_runs if _aware(r.started_at) >= day_start),
                        Decimal("0"),
                    )
                ),
                "estimated_cost_month_usd": str(
                    sum(
                        (r.total_estimated_cost_usd for r in role_runs if _aware(r.started_at) >= month_start),
                        Decimal("0"),
                    )
                ),
                "last_run": _run_dict(last, biz_names, task_titles) if last else None,
            }
        )

    return {
        "generated_at": now.isoformat(),
        "system": {
            "emergency_stop_active": stop.active,
            "emergency_stop_reason": stop.reason,
            "agent_execution_enabled": settings.agent_execution_enabled,
            "external_actions_enabled": settings.external_actions_enabled,
            "agent_provider": settings.agent_provider,
            "standing_auto_handover_enabled": settings.standing_auto_handover_enabled,
            "pending_approvals": int(pending_approvals),
            "open_tasks": len(open_tasks),
            "businesses_active": sum(1 for b in biz_rows if b.status == "active"),
            "businesses_paused": sum(1 for b in biz_rows if b.status == "paused"),
            "last_agent_activity_at": (
                _aware(latest_run_any.started_at).isoformat() if latest_run_any else None
            ),
            "worker_poll_interval_seconds": settings.worker_poll_interval_seconds,
            "spent_today_usd": str(spend.spent_today_usd),
            "spent_month_usd": str(spend.spent_month_usd),
            "daily_limit_usd": str(spend.daily_limit_usd),
            "monthly_limit_usd": str(spend.monthly_limit_usd),
        },
        "agents": agents,
        "recent_runs": [_run_dict(r, biz_names, task_titles) for r in runs[:20]],
    }
