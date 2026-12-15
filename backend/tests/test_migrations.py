import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError, IntegrityError

from app.db.models import AuditLog, SystemState


def test_emergency_stop_is_active_after_initial_setup(db_session):
    state = db_session.get(SystemState, 1)
    assert state is not None
    assert state.emergency_stop_active is True
    assert "Initial setup" in state.stop_reason
    assert state.updated_by == "system"


def test_initial_state_is_audited(db_session):
    rows = db_session.execute(select(AuditLog)).scalars().all()
    assert len(rows) == 1
    assert rows[0].event_type == "emergency_stop.initialized"
    assert rows[0].actor_type == "system"
    assert rows[0].details["active"] is True


def test_system_state_is_a_singleton(db_session):
    with pytest.raises(IntegrityError):
        db_session.execute(
            text(
                "INSERT INTO system_state (id, emergency_stop_active, updated_at) "
                "VALUES (2, false, CURRENT_TIMESTAMP)"
            )
        )
        db_session.commit()
    db_session.rollback()


def test_system_state_row_cannot_be_deleted(db_session):
    with pytest.raises(DBAPIError):
        db_session.execute(text("DELETE FROM system_state"))
        db_session.commit()
    db_session.rollback()
    assert db_session.get(SystemState, 1) is not None


def test_audit_actor_type_is_constrained(db_session):
    with pytest.raises(IntegrityError):
        db_session.add(AuditLog(actor_type="hacker", event_type="x", details={}))
        db_session.commit()
    db_session.rollback()
