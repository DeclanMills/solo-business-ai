"""Enforcement guards used by workers, agent checkpoints and external actions."""

import pytest
from sqlalchemy import text

from app.config import Settings
from app.db.models import SystemState
from app.services import emergency_stop as es
from app.services.emergency_stop import (
    Capability,
    CapabilityDisabledError,
    EmergencyStopActiveError,
)
from tests.conftest import OWNER_ID

GUARDS = {
    Capability.TASK_CLAIM: es.assert_can_claim_task,
    Capability.AGENT_CHECKPOINT: es.assert_agent_checkpoint,
    Capability.EXTERNAL_ACTION: es.assert_external_action_allowed,
}

REASON = "Owner clearing the stop during automated tests"


def unlocked_settings(settings: Settings) -> Settings:
    """Simulate a future milestone where capabilities are unlocked.

    ``model_copy`` skips validation, which is the only way to get these flags
    on; the real config refuses them in Milestone 1.
    """
    return settings.model_copy(
        update={"agent_execution_enabled": True, "external_actions_enabled": True}
    )


@pytest.mark.parametrize("capability", list(Capability))
def test_everything_blocked_on_initial_setup(db_session, settings, capability):
    with pytest.raises(EmergencyStopActiveError):
        GUARDS[capability](db_session, settings)


@pytest.mark.parametrize("capability", list(Capability))
def test_stop_overrides_unlocked_capabilities(db_session, settings, capability):
    with pytest.raises(EmergencyStopActiveError):
        GUARDS[capability](db_session, unlocked_settings(settings))


@pytest.mark.parametrize("capability", list(Capability))
def test_milestone_1_locks_still_block_after_clearing(db_session, settings, capability):
    es.clear(db_session, owner_id=str(OWNER_ID), reason=REASON)
    with pytest.raises(CapabilityDisabledError):
        GUARDS[capability](db_session, settings)


@pytest.mark.parametrize("capability", list(Capability))
def test_allowed_only_when_cleared_and_unlocked(db_session, settings, capability):
    es.clear(db_session, owner_id=str(OWNER_ID), reason=REASON)
    GUARDS[capability](db_session, unlocked_settings(settings))  # does not raise


def test_checkpoint_sees_stop_activated_mid_run(app, settings):
    """A worker session that already passed a checkpoint must see a new stop
    at the next checkpoint, even though the change came from another session."""
    unlocked = unlocked_settings(settings)
    owner_session = app.state.session_factory()
    worker_session = app.state.session_factory()
    try:
        es.clear(owner_session, owner_id=str(OWNER_ID), reason=REASON)
        es.assert_agent_checkpoint(worker_session, unlocked)  # turn 1 runs
        worker_session.commit()

        es.activate(owner_session, owner_id=str(OWNER_ID), reason="Halting mid-run for test")

        with pytest.raises(EmergencyStopActiveError, match="Halting mid-run"):
            es.assert_agent_checkpoint(worker_session, unlocked)  # turn 2 blocked
        with pytest.raises(EmergencyStopActiveError):
            es.assert_external_action_allowed(worker_session, unlocked)
        with pytest.raises(EmergencyStopActiveError):
            es.assert_can_claim_task(worker_session, unlocked)
    finally:
        owner_session.close()
        worker_session.close()


def test_missing_state_row_fails_closed(db_session, settings):
    es.clear(db_session, owner_id=str(OWNER_ID), reason=REASON)
    dialect = db_session.get_bind().dialect.name
    # Bypass the delete-protection trigger to simulate a corrupted database.
    if dialect == "postgresql":
        db_session.execute(text("ALTER TABLE system_state DISABLE TRIGGER system_state_no_delete"))
    else:
        db_session.execute(text("DROP TRIGGER system_state_no_delete"))
    db_session.execute(text("DELETE FROM system_state"))
    db_session.commit()

    status = es.get_status(db_session)
    assert status.active is True
    for guard in GUARDS.values():
        with pytest.raises(EmergencyStopActiveError):
            guard(db_session, unlocked_settings(settings))
    with pytest.raises(es.SystemStateMissingError):
        es.clear(db_session, owner_id=str(OWNER_ID), reason=REASON)
    assert db_session.get(SystemState, 1) is None
