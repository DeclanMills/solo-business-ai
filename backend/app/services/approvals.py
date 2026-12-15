"""Approval inbox and governance service (approve, reject, idempotent execution).

Execution gates (checked in order on every execution attempt)
-------------------------------------------------------------
1. **Idempotency**: If the approval has already been executed
   (``execution_status == 'executed'``), return the recorded result without
   re-running any side effect.
2. **Approval state**: Must be ``approved`` (``pending``, ``rejected``, and
   ``expired`` cannot execute).
3. **Global emergency stop**: Read fresh from the database. If active, block
   execution and write an append-only ``approval.execution_blocked`` audit row.
4. **Per-business pause / archive**: If the owning business is ``paused`` or
   ``archived``, block execution and write ``approval.execution_blocked``.
5. **External-action capability lock**: Checked via
   ``emergency_stop.assert_external_action_allowed``. Unlockable from
   Milestone 10 only when payments/delivery are fully configured.
6. **Execution**: the registered executor for the action type (e.g.
   ``publish_listing``) runs once. If it raises, the transaction is rolled back,
   the approval is marked ``failed`` and can be retried safely: every external
   write uses an idempotency key derived from the approval id.
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.owner import Owner
from app.config import Settings
from app.db.models import Approval, AuditLog, Business, Task
from app.db.scope import business_scope, owner_portfolio_scope
from app.services import emergency_stop
from app.services.emergency_stop import (
    CapabilityDisabledError,
    EmergencyStopActiveError,
)


class ApprovalNotFoundError(LookupError):
    pass


class ApprovalStateError(ValueError):
    pass


class ApprovalExecutionFailedError(RuntimeError):
    pass


class ApprovalExecutionBlockedError(RuntimeError):
    def __init__(self, reason_code: str, message: str) -> None:
        self.reason_code = reason_code
        super().__init__(message)


@dataclass(frozen=True)
class ApprovalExecutionOutcome:
    approval: Approval
    already_executed: bool


def request_approval(
    session: Session,
    *,
    business_id: UUID,
    owner: Owner,
    action_type: str,
    summary: str,
    payload: dict[str, Any],
    requested_by: str,
    task_id: UUID | None = None,
    idempotency_key: str | None = None,
) -> tuple[Approval, bool]:
    """Create a pending approval, or return the existing row for the same idempotency key."""
    now = datetime.now(timezone.utc)
    try:
        with business_scope(session, business_id) as scoped:
            if idempotency_key is not None:
                existing = session.execute(
                    scoped.select(Approval).where(Approval.idempotency_key == idempotency_key)
                ).scalar_one_or_none()
                if existing is not None:
                    return existing, False

            if task_id is not None and scoped.get(Task, task_id) is None:
                raise ApprovalNotFoundError("Task not found in this business.")

            approval = Approval(
                business_id=business_id,
                task_id=task_id,
                action_type=action_type,
                summary=summary,
                payload=payload,
                status="pending",
                requested_by=requested_by,
                idempotency_key=idempotency_key,
                execution_status="not_executed",
                created_at=now,
            )
            scoped.add(approval)
            session.flush()
            scoped.add(
                AuditLog(
                    business_id=business_id,
                    actor_type="owner",
                    actor_id=owner.user_id,
                    event_type="approval.requested",
                    target_type="approval",
                    target_id=str(approval.id),
                    details={
                        "action_type": action_type,
                        "summary": summary,
                        "task_id": str(task_id) if task_id else None,
                        "idempotency_key": idempotency_key,
                    },
                    created_at=now,
                )
            )
            session.commit()
    except ApprovalNotFoundError:
        session.rollback()
        raise
    except Exception:
        session.rollback()
        raise
    return approval, True


def list_approvals(
    session: Session,
    *,
    owner: Owner,
    status: str | None = None,
    business_id: UUID | None = None,
) -> list[Approval]:
    with owner_portfolio_scope(session, owner=owner):
        stmt = select(Approval).order_by(Approval.created_at.desc())
        if business_id is not None:
            stmt = stmt.where(Approval.business_id == business_id)
        if status is not None:
            stmt = stmt.where(Approval.status == status)
        return list(session.execute(stmt).scalars().all())


def get_approval(session: Session, *, business_id: UUID, approval_id: UUID) -> Approval:
    with business_scope(session, business_id) as scoped:
        approval = scoped.get(Approval, approval_id)
        if approval is None:
            raise ApprovalNotFoundError("Approval not found.")
        return approval


def approve_approval(
    session: Session, *, owner: Owner, approval_id: UUID, reason: str
) -> Approval:
    now = datetime.now(timezone.utc)
    try:
        with owner_portfolio_scope(session, owner=owner):
            approval = session.execute(
                select(Approval).where(Approval.id == approval_id)
            ).scalar_one_or_none()
            if approval is None:
                raise ApprovalNotFoundError("Approval not found.")
            if approval.status == "approved":
                # Idempotent: already approved, do not mutate or duplicate decision audit
                return approval
            if approval.status != "pending":
                raise ApprovalStateError(
                    f"Cannot approve an approval in status '{approval.status}'."
                )

            approval.status = "approved"
            approval.decided_by = owner.user_id
            approval.decision_reason = reason
            approval.decided_at = now
            session.add(
                AuditLog(
                    business_id=approval.business_id,
                    actor_type="owner",
                    actor_id=owner.user_id,
                    event_type="approval.approved",
                    target_type="approval",
                    target_id=str(approval.id),
                    details={"reason": reason, "action_type": approval.action_type},
                    created_at=now,
                )
            )
            session.commit()
    except (ApprovalNotFoundError, ApprovalStateError):
        session.rollback()
        raise
    except Exception:
        session.rollback()
        raise
    return approval


def reject_approval(
    session: Session, *, owner: Owner, approval_id: UUID, reason: str
) -> Approval:
    now = datetime.now(timezone.utc)
    try:
        with owner_portfolio_scope(session, owner=owner):
            approval = session.execute(
                select(Approval).where(Approval.id == approval_id)
            ).scalar_one_or_none()
            if approval is None:
                raise ApprovalNotFoundError("Approval not found.")
            if approval.status != "pending":
                raise ApprovalStateError(
                    f"Cannot reject an approval in status '{approval.status}'."
                )

            approval.status = "rejected"
            approval.decided_by = owner.user_id
            approval.decision_reason = reason
            approval.decided_at = now
            session.add(
                AuditLog(
                    business_id=approval.business_id,
                    actor_type="owner",
                    actor_id=owner.user_id,
                    event_type="approval.rejected",
                    target_type="approval",
                    target_id=str(approval.id),
                    details={"reason": reason, "action_type": approval.action_type},
                    created_at=now,
                )
            )
            session.commit()
    except (ApprovalNotFoundError, ApprovalStateError):
        session.rollback()
        raise
    except Exception:
        session.rollback()
        raise
    return approval


def _record_blocked_execution(
    session: Session,
    *,
    approval: Approval,
    owner: Owner,
    reason_code: str,
    message: str,
) -> None:
    now = datetime.now(timezone.utc)
    approval.execution_status = "blocked"
    session.add(
        AuditLog(
            business_id=approval.business_id,
            actor_type="owner",
            actor_id=owner.user_id,
            event_type="approval.execution_blocked",
            target_type="approval",
            target_id=str(approval.id),
            details={"reason_code": reason_code, "message": message},
            created_at=now,
        )
    )
    session.commit()


def _queue_initial_website(session: Session, settings, business_id: UUID) -> None:
    """Milestone 11 (Portfolio Manager rule): first live product -> build the website.

    Never fails the execution that triggered it."""
    import logging

    from app.websites.service import maybe_queue_initial_website_task

    try:
        maybe_queue_initial_website_task(session, settings, business_id=business_id)
    except Exception:  # noqa: BLE001
        session.rollback()
        logging.getLogger("solo.approvals").exception("Could not queue the website task for %s", business_id)


def execute_approval(
    session: Session,
    *,
    owner: Owner,
    approval_id: UUID,
    settings: Settings,
    executor: Callable[[Approval], dict[str, Any]] | None = None,
) -> ApprovalExecutionOutcome:
    """Execute an approved request idempotently after passing all governance gates."""
    with owner_portfolio_scope(session, owner=owner):
        approval = session.execute(
            select(Approval).where(Approval.id == approval_id)
        ).scalar_one_or_none()
        if approval is None:
            raise ApprovalNotFoundError("Approval not found.")

        # 1. Idempotency: never execute twice
        if approval.execution_status == "executed":
            return ApprovalExecutionOutcome(approval=approval, already_executed=True)

        # 2. Must be approved
        if approval.status != "approved":
            raise ApprovalStateError(
                f"Approval must be 'approved' before execution (current status: '{approval.status}')."
            )

        # 3. Global emergency stop (checked FIRST, fresh DB read)
        stop_state = emergency_stop.get_status(session)
        if stop_state.active:
            msg = f"Blocked by global emergency stop: {stop_state.reason}"
            _record_blocked_execution(
                session, approval=approval, owner=owner, reason_code="emergency_stop", message=msg
            )
            raise ApprovalExecutionBlockedError("emergency_stop", msg)

        # 4. Per-business pause / archive check
        business = session.execute(
            select(Business).where(Business.id == approval.business_id)
        ).scalar_one()
        if business.status in ("paused", "archived"):
            reason_code = f"business_{business.status}"
            msg = f"Blocked because business '{business.slug}' is {business.status}."
            _record_blocked_execution(
                session, approval=approval, owner=owner, reason_code=reason_code, message=msg
            )
            raise ApprovalExecutionBlockedError(reason_code, msg)

        # 5. External actions capability lock
        try:
            emergency_stop.assert_external_action_allowed(session, settings)
        except EmergencyStopActiveError as exc:
            _record_blocked_execution(
                session,
                approval=approval,
                owner=owner,
                reason_code="emergency_stop",
                message=str(exc),
            )
            raise ApprovalExecutionBlockedError("emergency_stop", str(exc)) from None
        except CapabilityDisabledError as exc:
            msg = "External actions are disabled."
            _record_blocked_execution(
                session,
                approval=approval,
                owner=owner,
                reason_code="external_actions_disabled",
                message=msg,
            )
            raise ApprovalExecutionBlockedError("external_actions_disabled", msg) from exc

        # 6. Execute once and record atomically
        if executor is None:
            from app.storefront.listings import EXECUTORS
            from app.websites.service import WEBSITE_EXECUTORS

            registered = {**EXECUTORS, **WEBSITE_EXECUTORS}.get(approval.action_type)
            if registered is not None:
                executor = lambda a: registered(session, settings, a)  # noqa: E731
        try:
            result = (
                executor(approval)
                if executor is not None
                else {"executed": True, "action_type": approval.action_type}
            )
        except Exception as exc:  # noqa: BLE001 - recorded, then surfaced to the caller
            session.rollback()
            message = f"{exc.__class__.__name__}: {exc}"[:1000]
            with owner_portfolio_scope(session, owner=owner):
                failed = session.execute(
                    select(Approval).where(Approval.id == approval_id)
                ).scalar_one()
                failed.execution_status = "failed"
                failed.execution_result = {"error": message}
                session.add(
                    AuditLog(
                        business_id=failed.business_id,
                        actor_type="owner",
                        actor_id=owner.user_id,
                        event_type="approval.execution_failed",
                        target_type="approval",
                        target_id=str(failed.id),
                        details={"action_type": failed.action_type, "error": message},
                        created_at=datetime.now(timezone.utc),
                    )
                )
                session.commit()
            raise ApprovalExecutionFailedError(message) from None
        now = datetime.now(timezone.utc)
        approval.execution_status = "executed"
        approval.executed_at = now
        approval.execution_result = result
        session.add(
            AuditLog(
                business_id=approval.business_id,
                actor_type="owner",
                actor_id=owner.user_id,
                event_type="approval.executed",
                target_type="approval",
                target_id=str(approval.id),
                details={"action_type": approval.action_type, "result": result},
                created_at=now,
            )
        )
        session.commit()
        if approval.action_type == "publish_listing" and settings is not None:
            _queue_initial_website(session, settings, approval.business_id)
        return ApprovalExecutionOutcome(approval=approval, already_executed=False)
