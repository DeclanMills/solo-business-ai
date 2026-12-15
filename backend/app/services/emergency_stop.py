"""Global emergency stop: state changes and enforcement guards.

Design rules
------------
* The stop state is always read fresh from the database (never cached), so a
  stop activated mid-run is seen at the very next checkpoint.
* If the state row cannot be found, the system fails closed (treated as
  stopped).
* Every change is written in the same transaction as an append-only audit
  record. If the audit insert fails, the state change is rolled back.
* Clearing the stop does NOT enable agents or external actions on its own:
  each capability also needs its own setting, and those settings are locked
  off in Milestone 1.
"""

from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.owner import Owner
from app.config import Settings
from app.db.models import SYSTEM_STATE_ID, AuditLog, SystemState
from app.db.scope import owner_portfolio_scope

MISSING_STATE_REASON = "System state record is missing; failing closed."


class Capability(str, Enum):
    TASK_CLAIM = "task_claim"
    AGENT_CHECKPOINT = "agent_checkpoint"
    EXTERNAL_ACTION = "external_action"


class ExecutionBlockedError(Exception):
    """Base class for every reason an action is refused."""

    def __init__(self, capability: Capability, message: str) -> None:
        self.capability = capability
        super().__init__(message)


class EmergencyStopActiveError(ExecutionBlockedError):
    def __init__(self, capability: Capability, reason: str | None) -> None:
        self.reason = reason
        super().__init__(
            capability, f"Blocked by global emergency stop ({capability.value}): {reason}"
        )


class CapabilityDisabledError(ExecutionBlockedError):
    def __init__(self, capability: Capability) -> None:
        super().__init__(capability, f"Capability '{capability.value}' is disabled")


class SystemStateMissingError(RuntimeError):
    pass


@dataclass(frozen=True)
class EmergencyStopStatus:
    active: bool
    reason: str | None
    updated_by: str | None
    updated_at: datetime | None


def _load_state(session: Session, *, for_update: bool = False) -> SystemState | None:
    stmt = (
        select(SystemState)
        .where(SystemState.id == SYSTEM_STATE_ID)
        .execution_options(populate_existing=True)
    )
    if for_update:
        stmt = stmt.with_for_update()
    return session.execute(stmt).scalar_one_or_none()


def get_status(session: Session) -> EmergencyStopStatus:
    row = _load_state(session)
    if row is None:
        return EmergencyStopStatus(
            active=True, reason=MISSING_STATE_REASON, updated_by=None, updated_at=None
        )
    return EmergencyStopStatus(
        active=row.emergency_stop_active,
        reason=row.stop_reason,
        updated_by=row.updated_by,
        updated_at=row.updated_at,
    )


def _change_state(
    session: Session, *, active: bool, owner_id: str, reason: str
) -> EmergencyStopStatus:
    row = _load_state(session, for_update=True)
    if row is None:
        session.rollback()
        raise SystemStateMissingError(MISSING_STATE_REASON)

    previous = row.emergency_stop_active
    now = datetime.now(timezone.utc)
    row.emergency_stop_active = active
    row.stop_reason = reason
    row.updated_by = owner_id
    row.updated_at = now

    try:
        with owner_portfolio_scope(session, owner=Owner(user_id=owner_id)):
            session.add(
                AuditLog(
                    actor_type="owner",
                    actor_id=owner_id,
                    event_type="emergency_stop.activated" if active else "emergency_stop.cleared",
                    target_type="system_state",
                    target_id=str(SYSTEM_STATE_ID),
                    details={"reason": reason, "previous_active": previous, "new_active": active},
                    created_at=now,
                )
            )
            session.commit()
    except Exception:
        session.rollback()
        raise
    return get_status(session)


def activate(session: Session, *, owner_id: str, reason: str) -> EmergencyStopStatus:
    return _change_state(session, active=True, owner_id=owner_id, reason=reason)


def clear(session: Session, *, owner_id: str, reason: str) -> EmergencyStopStatus:
    return _change_state(session, active=False, owner_id=owner_id, reason=reason)


def _capability_enabled(settings: Settings, capability: Capability) -> bool:
    if capability is Capability.EXTERNAL_ACTION:
        return settings.external_actions_enabled
    return settings.agent_execution_enabled


def assert_allowed(session: Session, settings: Settings, capability: Capability) -> None:
    """Raise unless ``capability`` may run right now.

    Order matters: the emergency stop is checked first so that it is always
    reported as the blocking reason while it is active.
    """
    status = get_status(session)
    if status.active:
        raise EmergencyStopActiveError(capability, status.reason)
    if not _capability_enabled(settings, capability):
        raise CapabilityDisabledError(capability)


def assert_can_claim_task(session: Session, settings: Settings) -> None:
    """Call before a worker claims a queued task."""
    assert_allowed(session, settings, Capability.TASK_CLAIM)


def assert_agent_checkpoint(session: Session, settings: Settings) -> None:
    """Call before every agent turn and every tool call."""
    assert_allowed(session, settings, Capability.AGENT_CHECKPOINT)


def assert_external_action_allowed(session: Session, settings: Settings) -> None:
    """Call before executing any external or approved side-effecting action."""
    assert_allowed(session, settings, Capability.EXTERNAL_ACTION)
