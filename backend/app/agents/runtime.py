"""Bounded agent task worker and turn-by-turn safety runtime.

Safety guarantees
-----------------
* **Emergency stop checked on claim AND before every turn** via fresh DB reads.
* **Per-business pause/archive checked on claim AND before every turn**.
* **Hard limits enforced**:
  - ``cost_limit_usd`` (exact ``Decimal``; halts immediately if exceeded)
  - ``max_turns``
  - ``timeout_seconds``
  - ``retry_limit`` (only transient execution errors retry; safety halts never retry)
* **Strict financial separation**: every turn records an ``AIUsageCost`` row
  (estimated USD, 6-decimal fixed precision) and NEVER writes to ``financial_entries``.
* **No direct external actions**: if a turn proposes an external action, the
  runtime creates a ``pending`` ``Approval`` row and halts in ``awaiting_approval``.
"""

from collections.abc import Callable
from datetime import datetime, timezone
from decimal import Decimal
import time
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.agents.image_client import ImageClient, build_image_client
from app.agents.finance_client import FINANCE_MODEL, DeterministicFinanceClient
from app.agents.memory import record_memory, recent_memory_for_context
from app.agents.models import (
    AgentModelClient,
    DETERMINISTIC_ROLES,
    AgentRole,
    TurnRequest,
    resolve_model_for_role,
)
from app.agents.tracing import TraceRecorder, create_default_tracer
from app.auth.owner import Owner
from app.config import Settings
from app.db.models import (
    AIUsageCost,
    AgentRun,
    Approval,
    AuditLog,
    Business,
    Deliverable,
    FinancialEntry,
    Product,
    StorefrontListing,
    Task,
)
from app.db.scope import business_scope, owner_portfolio_scope
from app.deliverables.common import DeliverableSpecError
from app.deliverables.registry import UnknownGeneratorError
from app.deliverables.service import generate_and_store_deliverables
from app.services import emergency_stop
from app.services.finance_agent import (
    build_business_finance_report,
    compact_report_for_context,
)
from app.services.emergency_stop import EmergencyStopActiveError

AI_COST_QUANTUM = Decimal("0.000001")


class TaskNotClaimableError(ValueError):
    pass


CONTEXT_DELIVERABLES = 10


def _q_cost(value: Decimal) -> Decimal:
    return value.quantize(AI_COST_QUANTUM)


def _fresh_business_status(session: Session, business_id: UUID) -> str | None:
    return session.execute(
        select(Business.status)
        .where(Business.id == business_id)
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()


def _build_business_context(
    scoped, session: Session, business_id: UUID, settings: Settings | None = None
) -> dict:
    """Build a strictly real database snapshot for the agent prompt."""
    biz = session.get(Business, business_id)
    if biz is None:
        return {}

    products = list(
        session.execute(scoped.select(Product).order_by(Product.created_at.asc())).scalars().all()
    )
    fin_rows = session.execute(
        select(
            FinancialEntry.currency,
            FinancialEntry.entry_type,
            func.coalesce(func.sum(FinancialEntry.amount), 0),
        )
        .where(FinancialEntry.business_id == business_id)
        .group_by(FinancialEntry.currency, FinancialEntry.entry_type)
    ).all()

    net_by_currency: dict[str, Decimal] = {}
    for currency, entry_type, total in fin_rows:
        dec = Decimal(str(total))
        current = net_by_currency.get(currency, Decimal("0.00"))
        net_by_currency[currency] = current + dec if entry_type == "revenue" else current - dec

    ai_total = session.execute(
        select(func.coalesce(func.sum(AIUsageCost.estimated_cost_usd), 0)).where(
            AIUsageCost.business_id == business_id
        )
    ).scalar_one()

    return {
        "business_name": biz.name,
        "business_slug": biz.slug,
        "business_description": biz.description,
        "business_currency": biz.currency,
        "monthly_budget_usd": str(biz.monthly_budget_usd) if biz.monthly_budget_usd else None,
        "products": [
            {
                "name": p.name,
                "status": p.status,
                "unit_price": str(p.unit_price) if p.unit_price is not None else None,
                "currency": p.currency,
            }
            for p in products
        ],
        "actual_net_by_currency": {k: f"{v:.2f}" for k, v in sorted(net_by_currency.items())},
        "estimated_ai_usage_cost_usd": f"{Decimal(str(ai_total)):.6f}",
        "recent_memory": recent_memory_for_context(scoped, session),
        "live_listings": [
            {
                "title": li.title,
                "headline": li.headline,
                "price": str(li.price),
                "currency": li.currency,
            }
            for li in session.execute(
                scoped.select(StorefrontListing)
                .where(StorefrontListing.status == "live")
                .order_by(StorefrontListing.published_at.desc())
                .limit(20)
            ).scalars()
        ],
        "deliverables": [
            {
                "title": d.title,
                "generator_key": d.generator_key,
                "variant": d.variant,
                "version": d.version,
                "validation_status": d.validation_status,
                "approval_status": d.approval_status,
            }
            for d in session.execute(
                scoped.select(Deliverable).order_by(Deliverable.created_at.desc()).limit(CONTEXT_DELIVERABLES)
            ).scalars()
        ],
        **(
            {"finance_report": compact_report_for_context(
                build_business_finance_report(session, settings, business_id=business_id)
            )}
            if settings is not None
            else {}
        ),
    }


def claim_next_task(
    session: Session,
    settings: Settings,
    *,
    owner: Owner,
    business_id: UUID | None = None,
) -> Task | None:
    """Claim the oldest queued task from an active (non-paused, non-archived) business.

    Raises ``EmergencyStopActiveError`` or ``CapabilityDisabledError`` if task
    claiming is not permitted right now.
    """
    emergency_stop.assert_can_claim_task(session, settings)

    now = datetime.now(timezone.utc)
    with owner_portfolio_scope(session, owner=owner):
        stmt = (
            select(Task)
            .join(Business, Business.id == Task.business_id)
            .where(
                Task.status == "queued",
                Business.status.notin_(("paused", "archived")),
            )
            .order_by(Task.created_at.asc())
        )
        if business_id is not None:
            stmt = stmt.where(Task.business_id == business_id)

        task = session.execute(stmt.limit(1)).scalar_one_or_none()
        if task is None:
            return None

        task.status = "claimed"
        task.updated_at = now
        session.add(
            AuditLog(
                business_id=task.business_id,
                actor_type="agent",
                actor_id=task.assigned_agent or "worker",
                event_type="task.claimed",
                target_type="task",
                target_id=str(task.id),
                details={"task_type": task.task_type, "title": task.title},
                created_at=now,
            )
        )
        session.commit()
        return task


def execute_task(
    session: Session,
    settings: Settings,
    *,
    business_id: UUID,
    task_id: UUID,
    agent_role: AgentRole,
    model_client: AgentModelClient,
    model_override: str | None = None,
    tracer: TraceRecorder | None = None,
    clock: Callable[[], float] = time.monotonic,
    image_client: ImageClient | None = None,
) -> AgentRun:
    """Execute one task with turn-by-turn emergency-stop, pause, cost, turn, timeout, and retry guards."""
    emergency_stop.assert_can_claim_task(session, settings)
    if agent_role in DETERMINISTIC_ROLES:
        # The Finance Agent never calls an LLM, whatever client was passed in.
        model_client = DeterministicFinanceClient()
        model_name = FINANCE_MODEL
    else:
        model_name = model_override or resolve_model_for_role(settings, agent_role)
    active_tracer = tracer or create_default_tracer(settings)

    started_mono = clock()
    now = datetime.now(timezone.utc)

    with business_scope(session, business_id) as scoped:
        biz_status = _fresh_business_status(session, business_id)
        if biz_status is None:
            raise TaskNotClaimableError("Business not found.")
        if biz_status in ("paused", "archived"):
            raise TaskNotClaimableError(
                f"Cannot execute task while business is {biz_status}."
            )

        task = scoped.get(Task, task_id)
        if task is None:
            raise TaskNotClaimableError("Task not found in this business.")
        if task.status not in ("queued", "claimed"):
            raise TaskNotClaimableError(
                f"Task must be queued or claimed to execute (current status: '{task.status}')."
            )

        cost_limit = (
            task.cost_limit_usd
            if task.cost_limit_usd is not None
            else settings.default_task_cost_limit_usd
        )
        max_turns = task.max_turns or settings.default_task_max_turns
        timeout_seconds = task.timeout_seconds or settings.default_task_timeout_seconds
        business_context = _build_business_context(scoped, session, business_id, settings)

        run = AgentRun(
            business_id=business_id,
            task_id=task.id,
            agent_role=agent_role,
            provider=model_client.provider,
            model=model_name,
            status="running",
            turns_used=0,
            total_input_tokens=0,
            total_output_tokens=0,
            total_estimated_cost_usd=Decimal("0.000000"),
            started_at=now,
        )
        scoped.add(run)
        task.status = "running"
        task.assigned_agent = agent_role
        task.updated_at = now
        session.flush()

        trace_id = active_tracer.start_trace(
            business_id=business_id, task_id=task.id, run_id=run.id, agent_role=agent_role
        )
        run.trace_id = trace_id
        scoped.add(
            AuditLog(
                business_id=business_id,
                actor_type="agent",
                actor_id=f"agent:{agent_role}",
                event_type="agent_run.started",
                target_type="agent_run",
                target_id=str(run.id),
                details={
                    "task_id": str(task.id),
                    "model": model_name,
                    "cost_limit_usd": str(cost_limit),
                    "max_turns": max_turns,
                    "timeout_seconds": timeout_seconds,
                    "trace_id": trace_id,
                },
                created_at=now,
            )
        )
        # Capture identifiers before commit: RLS scope ends at commit, so expired
        # ORM attributes cannot be reloaded outside business_scope (NOBYPASSRLS role).
        run_id = run.id
        task_title = task.title
        task_description = task.description
        session.commit()

    # Turn-by-turn execution loop (re-entering business_scope per commit so RLS stays clean)
    previous_summary: str | None = None
    turn_number = 0

    while True:
        turn_number += 1

        # Checkpoint 1: Global emergency stop (fresh DB read)
        try:
            emergency_stop.assert_agent_checkpoint(session, settings)
        except EmergencyStopActiveError as exc:
            return _finish_run(
                session,
                business_id=business_id,
                run_id=run_id,
                task_id=task_id,
                agent_role=agent_role,
                run_status="halted_emergency_stop",
                task_status="failed",
                event_type="agent_run.halted",
                error_message=str(exc),
                tracer=active_tracer,
                trace_id=trace_id,
            )

        # Checkpoint 2: Per-business pause / archive (fresh DB read)
        with business_scope(session, business_id):
            biz_status = _fresh_business_status(session, business_id)
        session.rollback()  # never hold an idle-in-transaction snapshot across model calls
        if biz_status in ("paused", "archived"):
            return _finish_run(
                session,
                business_id=business_id,
                run_id=run_id,
                task_id=task_id,
                agent_role=agent_role,
                run_status="halted_business_paused",
                task_status="failed",
                event_type="agent_run.halted",
                error_message=f"Halted mid-run because business is {biz_status}.",
                tracer=active_tracer,
                trace_id=trace_id,
            )

        # Checkpoint 3: Timeout
        if (clock() - started_mono) >= timeout_seconds:
            return _finish_run(
                session,
                business_id=business_id,
                run_id=run_id,
                task_id=task_id,
                agent_role=agent_role,
                run_status="failed_timeout",
                task_status="failed",
                event_type="agent_run.failed",
                error_message=f"Task exceeded timeout limit of {timeout_seconds}s.",
                tracer=active_tracer,
                trace_id=trace_id,
            )

        # Checkpoint 4: Max turns
        if turn_number > max_turns:
            return _finish_run(
                session,
                business_id=business_id,
                run_id=run_id,
                task_id=task_id,
                agent_role=agent_role,
                run_status="failed_max_turns",
                task_status="failed",
                event_type="agent_run.failed",
                error_message=f"Task exceeded max turns limit ({max_turns}).",
                tracer=active_tracer,
                trace_id=trace_id,
            )

        # Execute turn via pluggable model client
        try:
            turn_result = model_client.run_turn(
                TurnRequest(
                    business_id=business_id,
                    task_id=task_id,
                    agent_role=agent_role,
                    model=model_name,
                    turn_number=turn_number,
                    task_title=task_title,
                    task_description=task_description,
                    previous_summary=previous_summary,
                    business_context=business_context,
                )
            )
        except Exception as exc:
            return _handle_transient_error(
                session,
                business_id=business_id,
                run_id=run_id,
                task_id=task_id,
                agent_role=agent_role,
                error_message=str(exc),
                tracer=active_tracer,
                trace_id=trace_id,
            )

        turn_cost = _q_cost(turn_result.estimated_cost_usd)
        active_tracer.record_turn(
            trace_id=trace_id,
            turn_number=turn_number,
            provider=turn_result.provider,
            model=turn_result.model,
            input_tokens=turn_result.input_tokens,
            output_tokens=turn_result.output_tokens,
            estimated_cost_usd=turn_cost,
        )

        # Record estimated AI usage cost strictly in ai_usage_costs (never financial_entries)
        turn_now = datetime.now(timezone.utc)
        abandoned = False
        with business_scope(session, business_id) as scoped:
            run_row = session.execute(
                scoped.select(AgentRun)
                .where(AgentRun.id == run_id)
                .execution_options(populate_existing=True)
            ).scalar_one_or_none()
            assert run_row is not None
            run_row.turns_used += 1
            run_row.total_input_tokens += turn_result.input_tokens
            run_row.total_output_tokens += turn_result.output_tokens
            run_row.total_estimated_cost_usd = _q_cost(
                run_row.total_estimated_cost_usd + turn_cost
            )
            if agent_role not in DETERMINISTIC_ROLES:
                scoped.add(
                    AIUsageCost(
                        business_id=business_id,
                        task_id=task_id,
                        provider=turn_result.provider,
                        model=turn_result.model,
                        input_tokens=turn_result.input_tokens,
                        output_tokens=turn_result.output_tokens,
                        estimated_cost_usd=turn_cost,
                        trace_id=trace_id,
                        recorded_at=turn_now,
                    )
                )
            if run_row.status != "running":
                # Another worker already recovered this run after a timeout;
                # keep the recorded spend accurate without clobbering state.
                abandoned = True
                abandoned_status = run_row.status
            else:
                run_row.output_summary = turn_result.output_text
            accumulated_cost = run_row.total_estimated_cost_usd
            session.commit()

        if abandoned:
            active_tracer.finish_trace(trace_id=trace_id, status=abandoned_status)
            return run_row

        previous_summary = turn_result.output_text

        # Checkpoint 5: Cost limit (checked after recording turn cost)
        if accumulated_cost > cost_limit:
            return _finish_run(
                session,
                business_id=business_id,
                run_id=run_id,
                task_id=task_id,
                agent_role=agent_role,
                run_status="failed_cost_limit",
                task_status="failed",
                event_type="agent_run.failed",
                error_message=(
                    f"Estimated AI cost (${accumulated_cost}) exceeded task limit (${cost_limit})."
                ),
                tracer=active_tracer,
                trace_id=trace_id,
            )

        # Agent-driven internal deliverable generation + automated QA + Approval Inbox handoff
        created_deliverables: list[Deliverable] = []
        if turn_result.deliverable_request is not None:
            dreq = turn_result.deliverable_request
            gen_ctx = {
                "title": dreq.title,
                "currency": business_context.get("business_currency") or "GBP",
                **dreq.context,
            }
            gen_ctx.pop("ai_image_png", None)  # only the platform may supply image bytes
            if dreq.generator_key == "marketing_assets":
                ai_png, accumulated_cost = _maybe_generate_marketing_image(
                    session,
                    settings,
                    business_id=business_id,
                    task_id=task_id,
                    run_id=run_id,
                    agent_role=agent_role,
                    trace_id=trace_id,
                    title=dreq.title,
                    context=gen_ctx,
                    accumulated_cost=accumulated_cost,
                    cost_limit=cost_limit,
                    image_client=image_client,
                )
                if ai_png is not None:
                    gen_ctx["ai_image_png"] = ai_png
            try:
                created_deliverables = generate_and_store_deliverables(
                    session,
                    settings,
                    business_id=business_id,
                    generator_key=dreq.generator_key,
                    context=gen_ctx,
                    originating_task_id=task_id,
                    approval_status="pending_approval",
                    actor_type="agent",
                    actor_id=f"agent:{agent_role}",
                )
            except (UnknownGeneratorError, DeliverableSpecError) as exc:
                session.rollback()
                return _handle_transient_error(
                    session,
                    business_id=business_id,
                    run_id=run_id,
                    task_id=task_id,
                    agent_role=agent_role,
                    error_message=f"Deliverable request rejected: {exc}"[:1000],
                    tracer=active_tracer,
                    trace_id=trace_id,
                )

        # Milestone 11: Website Agent spec -> validated pending version + publish_website approval
        website_spec: dict | None = None
        if agent_role == "website" and turn_result.website_spec is not None:
            from app.websites.service import PUBLISH_WEBSITE_ACTION, WebsiteSpecError, validate_agent_spec

            try:
                website_spec = validate_agent_spec(turn_result.website_spec)
            except WebsiteSpecError as exc:
                return _handle_transient_error(
                    session,
                    business_id=business_id,
                    run_id=run_id,
                    task_id=task_id,
                    agent_role=agent_role,
                    error_message=f"Website spec rejected: {exc}"[:1000],
                    tracer=active_tracer,
                    trace_id=trace_id,
                )

        # External action / deliverable governance: NEVER publish directly; create pending approval
        effective_proposal = turn_result.proposed_approval
        if website_spec is not None:
            from app.agents.models import ProposedApproval
            from app.websites.service import publish_summary

            effective_proposal = ProposedApproval(
                action_type=PUBLISH_WEBSITE_ACTION,
                summary=publish_summary(None, 0, website_spec).replace(" v0 ", " "),
                payload={},  # filled with the version id below
                idempotency_key=f"website-{task_id}-t{turn_number}",
            )
        if effective_proposal is None and created_deliverables:
            from app.agents.models import ProposedApproval

            all_qa_ok = all(d.validation_status == "passed" for d in created_deliverables)
            file_list = ", ".join(f"{d.file_name} (v{d.version})" for d in created_deliverables)
            effective_proposal = ProposedApproval(
                action_type="deliverable_review",
                summary=(
                    f"Generated {len(created_deliverables)} deliverable file(s) "
                    f"[QA: {'PASSED' if all_qa_ok else 'FAILED'}]: {file_list}. "
                    "Review and download before publishing externally."
                ),
                payload={
                    "deliverable_ids": [str(d.id) for d in created_deliverables],
                    "files": [d.file_name for d in created_deliverables],
                    "validation_all_passed": all_qa_ok,
                },
                idempotency_key=f"deliverable-{task_id}-t{turn_number}",
            )

        if effective_proposal is not None:
            proposed = effective_proposal
            appr_now = datetime.now(timezone.utc)
            with business_scope(session, business_id) as scoped:
                approval = Approval(
                    business_id=business_id,
                    task_id=task_id,
                    action_type=proposed.action_type,
                    summary=proposed.summary,
                    payload=proposed.payload,
                    status="pending",
                    requested_by=f"agent:{agent_role}",
                    idempotency_key=proposed.idempotency_key,
                    execution_status="not_executed",
                    created_at=appr_now,
                )
                scoped.add(approval)
                session.flush()
                if website_spec is not None:
                    from app.websites.service import add_pending_version, publish_summary

                    version = add_pending_version(
                        session, scoped, business_id=business_id, spec=website_spec,
                        approval_id=approval.id, task_id=task_id, created_by=f"agent:{agent_role}",
                    )
                    approval.payload = {"version_id": str(version.id), "version": version.version}
                    approval.summary = publish_summary(None, version.version, website_spec)
                for deliv in created_deliverables:
                    d_row = scoped.get(Deliverable, deliv.id)
                    if d_row is not None:
                        d_row.approval_id = approval.id
                        d_row.approval_status = "pending_approval"
                scoped.add(
                    AuditLog(
                        business_id=business_id,
                        actor_type="agent",
                        actor_id=f"agent:{agent_role}",
                        event_type="approval.requested",
                        target_type="approval",
                        target_id=str(approval.id),
                        details={
                            "action_type": proposed.action_type,
                            "summary": proposed.summary,
                            "task_id": str(task_id),
                            "run_id": str(run_id),
                            "deliverable_count": len(created_deliverables),
                        },
                        created_at=appr_now,
                    )
                )
                session.commit()

            return _finish_run(
                session,
                business_id=business_id,
                run_id=run_id,
                task_id=task_id,
                agent_role=agent_role,
                run_status="awaiting_approval",
                task_status="awaiting_approval",
                event_type="agent_run.awaiting_approval",
                error_message=None,
                tracer=active_tracer,
                trace_id=trace_id,
            )

        if turn_result.done:
            return _finish_run(
                session,
                business_id=business_id,
                run_id=run_id,
                task_id=task_id,
                agent_role=agent_role,
                run_status="completed",
                task_status="completed",
                event_type="agent_run.completed",
                error_message=None,
                tracer=active_tracer,
                trace_id=trace_id,
            )


def _finish_run(
    session: Session,
    *,
    business_id: UUID,
    run_id: UUID,
    task_id: UUID,
    agent_role: str,
    run_status: str,
    task_status: str,
    event_type: str,
    error_message: str | None,
    tracer: TraceRecorder,
    trace_id: str,
) -> AgentRun:
    now = datetime.now(timezone.utc)
    with business_scope(session, business_id) as scoped:
        run_row = session.execute(
            scoped.select(AgentRun)
            .where(AgentRun.id == run_id)
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()
        task_row = scoped.get(Task, task_id)
        assert run_row is not None and task_row is not None
        if run_row.status != "running":
            # Already recovered/abandoned by another worker; do not clobber task state.
            return run_row
        run_row.status = run_status
        run_row.error_message = error_message
        run_row.finished_at = now
        task_row.status = task_status
        task_row.updated_at = now
        scoped.add(
            AuditLog(
                business_id=business_id,
                actor_type="agent",
                actor_id=f"agent:{agent_role}",
                event_type=event_type,
                target_type="agent_run",
                target_id=str(run_row.id),
                details={
                    "task_id": str(task_id),
                    "status": run_status,
                    "turns_used": run_row.turns_used,
                    "total_estimated_cost_usd": str(run_row.total_estimated_cost_usd),
                    "error_message": error_message,
                },
                created_at=now,
            )
        )
        session.commit()
        output_summary = run_row.output_summary
        task_title = task_row.title
    tracer.finish_trace(trace_id=trace_id, status=run_status)
    if run_status in ("completed", "awaiting_approval") and output_summary:
        record_memory(
            session,
            business_id=business_id,
            source_agent_role=agent_role,
            source_task_id=task_id,
            title=task_title,
            content=output_summary,
        )
    return run_row


def _maybe_generate_marketing_image(
    session: Session,
    settings: Settings,
    *,
    business_id: UUID,
    task_id: UUID,
    run_id: UUID,
    agent_role: str,
    trace_id: str,
    title: str,
    context: dict,
    accumulated_cost: Decimal,
    cost_limit: Decimal,
    image_client: ImageClient | None,
) -> tuple[bytes | None, Decimal]:
    """Optionally call the opt-in OpenAI Image API; fall back to local Pillow rendering.

    The image cost is recorded in ``ai_usage_costs`` and added to the run total.
    The call is skipped (Pillow fallback) if it would push the run past its
    task cost limit, so the image API can never overspend a task.
    """
    if not settings.openai_image_generation_enabled:
        return None, accumulated_cost
    client = image_client
    if client is None:
        try:
            client = build_image_client(settings)
        except Exception as exc:  # misconfiguration -> safe local fallback
            _audit_image_event(session, business_id, agent_role, run_id, "skipped", str(exc))
            return None, accumulated_cost
        if client is None:
            return None, accumulated_cost

    projected = _q_cost(accumulated_cost + settings.openai_image_cost_per_image_usd)
    if projected > cost_limit:
        _audit_image_event(
            session,
            business_id,
            agent_role,
            run_id,
            "skipped",
            f"Image cost would exceed task limit (${projected} > ${cost_limit}); used local Pillow preview.",
        )
        return None, accumulated_cost

    prompt = (
        f"Clean, professional product preview artwork for '{title}'. "
        f"{context.get('headline') or ''} {context.get('subheadline') or ''}. "
        "No text, no logos, no people's faces, no fake ratings."
    )
    try:
        image = client.generate(prompt)
    except Exception as exc:
        _audit_image_event(session, business_id, agent_role, run_id, "failed", str(exc)[:300])
        return None, accumulated_cost

    image_cost = _q_cost(image.estimated_cost_usd)
    with business_scope(session, business_id) as scoped:
        run_row = scoped.get(AgentRun, run_id)
        assert run_row is not None
        run_row.total_estimated_cost_usd = _q_cost(run_row.total_estimated_cost_usd + image_cost)
        scoped.add(
            AIUsageCost(
                business_id=business_id,
                task_id=task_id,
                provider=image.provider,
                model=image.model,
                input_tokens=0,
                output_tokens=0,
                estimated_cost_usd=image_cost,
                trace_id=trace_id,
                recorded_at=datetime.now(timezone.utc),
            )
        )
        new_total = run_row.total_estimated_cost_usd
        session.commit()
    _audit_image_event(session, business_id, agent_role, run_id, "generated", f"cost ${image_cost}")
    return image.png_bytes, new_total


def _audit_image_event(
    session: Session, business_id: UUID, agent_role: str, run_id: UUID, outcome: str, detail: str
) -> None:
    with business_scope(session, business_id) as scoped:
        scoped.add(
            AuditLog(
                business_id=business_id,
                actor_type="agent",
                actor_id=f"agent:{agent_role}",
                event_type=f"marketing_image.{outcome}",
                target_type="agent_run",
                target_id=str(run_id),
                details={"detail": detail},
                created_at=datetime.now(timezone.utc),
            )
        )
        session.commit()


def _handle_transient_error(
    session: Session,
    *,
    business_id: UUID,
    run_id: UUID,
    task_id: UUID,
    agent_role: str,
    error_message: str,
    tracer: TraceRecorder,
    trace_id: str,
) -> AgentRun:
    now = datetime.now(timezone.utc)
    with business_scope(session, business_id) as scoped:
        run_row = session.execute(
            scoped.select(AgentRun)
            .where(AgentRun.id == run_id)
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()
        task_row = scoped.get(Task, task_id)
        assert run_row is not None and task_row is not None
        if run_row.status != "running":
            # Already recovered/abandoned by another worker; do not clobber task state.
            return run_row
        run_row.status = "failed_error"
        run_row.error_message = error_message
        run_row.finished_at = now

        will_retry = task_row.retry_count < task_row.retry_limit
        if will_retry:
            task_row.retry_count += 1
            task_row.status = "queued"
            event_type = "agent_run.retry_scheduled"
        else:
            task_row.status = "failed"
            event_type = "agent_run.failed"
        task_row.updated_at = now

        scoped.add(
            AuditLog(
                business_id=business_id,
                actor_type="agent",
                actor_id=f"agent:{agent_role}",
                event_type=event_type,
                target_type="agent_run",
                target_id=str(run_row.id),
                details={
                    "task_id": str(task_id),
                    "error_message": error_message,
                    "retry_count": task_row.retry_count,
                    "retry_limit": task_row.retry_limit,
                    "requeued": will_retry,
                },
                created_at=now,
            )
        )
        session.commit()
    tracer.finish_trace(trace_id=trace_id, status="failed_error", metadata={"requeued": will_retry})
    return run_row


def create_product_handover_task(
    session: Session,
    *,
    business_id: UUID,
    research_task: Task,
    research_output: str,
    actor_type: str = "agent",
    actor_id: str = "agent:research",
) -> Task:
    """Create a follow-up Product Agent task pre-populated with completed Research findings."""
    now = datetime.now(timezone.utc)
    title = f"Build product & deliverables from: {research_task.title}"[:200]
    description = (
        "Develop the product specification, fair-market pricing, listing copy, and generate "
        "downloadable deliverable files (using ```deliverable_request``` when applicable) "
        "based on the completed Research findings below:\n\n"
        f"{research_output}"
    )
    with business_scope(session, business_id) as scoped:
        product_task = Task(
            business_id=business_id,
            title=title,
            description=description,
            task_type="product",
            status="queued",
            cost_limit_usd=research_task.cost_limit_usd,
            max_turns=research_task.max_turns,
            timeout_seconds=research_task.timeout_seconds,
            retry_limit=research_task.retry_limit,
            created_at=now,
            updated_at=now,
        )
        scoped.add(product_task)
        session.flush()
        scoped.add(
            AuditLog(
                business_id=business_id,
                actor_type=actor_type,
                actor_id=actor_id,
                event_type="task.auto_handover",
                target_type="task",
                target_id=str(product_task.id),
                details={
                    "source_task_id": str(research_task.id),
                    "target_role": "product",
                },
                created_at=now,
            )
        )
        session.commit()
        # Re-enter the scope: it is transaction-local and ends at commit (RLS).
        with business_scope(session, business_id):
            session.refresh(product_task)
    return product_task
