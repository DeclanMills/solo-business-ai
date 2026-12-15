import pytest
from sqlalchemy import select

from app.db.models import AuditLog, SystemState
from tests.conftest import OTHER_USER_ID, OWNER_ID, auth_header, make_token

BASE = "/api/v1/system/emergency-stop"
CLEAR_REASON = "Owner reviewed setup and is clearing the stop for testing"
ACTIVATE_REASON = "Suspicious activity observed; halting everything now"


def owner_events(session):
    return (
        session.execute(
            select(AuditLog).where(AuditLog.actor_type == "owner").order_by(AuditLog.created_at)
        )
        .scalars()
        .all()
    )


def test_stop_is_active_by_default(client, owner_headers):
    body = client.get(BASE, headers=owner_headers).json()
    assert body["active"] is True
    assert body["agent_execution_enabled"] is False
    assert body["external_actions_enabled"] is False


def test_owner_can_clear_and_it_is_audited(client, owner_headers, db_session):
    response = client.post(f"{BASE}/clear", json={"reason": CLEAR_REASON}, headers=owner_headers)
    assert response.status_code == 200
    body = response.json()
    assert body["active"] is False
    assert body["reason"] == CLEAR_REASON
    assert body["updated_by"] == str(OWNER_ID)
    # Clearing the stop does not enable agents or external actions.
    assert body["agent_execution_enabled"] is False
    assert body["external_actions_enabled"] is False

    events = owner_events(db_session)
    assert len(events) == 1
    event = events[0]
    assert event.event_type == "emergency_stop.cleared"
    assert event.actor_id == str(OWNER_ID)
    assert event.target_type == "system_state"
    assert event.details == {
        "reason": CLEAR_REASON,
        "previous_active": True,
        "new_active": False,
    }


def test_owner_can_reactivate_and_it_is_audited(client, owner_headers, db_session):
    client.post(f"{BASE}/clear", json={"reason": CLEAR_REASON}, headers=owner_headers)
    response = client.post(
        f"{BASE}/activate", json={"reason": ACTIVATE_REASON}, headers=owner_headers
    )
    assert response.status_code == 200
    assert response.json()["active"] is True

    events = owner_events(db_session)
    assert [e.event_type for e in events] == [
        "emergency_stop.cleared",
        "emergency_stop.activated",
    ]
    assert events[1].details["previous_active"] is False
    assert events[1].details["reason"] == ACTIVATE_REASON


def test_repeated_activation_is_still_audited(client, owner_headers, db_session):
    for _ in range(2):
        r = client.post(f"{BASE}/activate", json={"reason": ACTIVATE_REASON}, headers=owner_headers)
        assert r.status_code == 200
    assert len(owner_events(db_session)) == 2


@pytest.mark.parametrize("action", ["activate", "clear"])
@pytest.mark.parametrize(
    "payload",
    [
        pytest.param({}, id="missing-reason"),
        pytest.param({"reason": ""}, id="empty"),
        pytest.param({"reason": "          "}, id="whitespace"),
        pytest.param({"reason": "too short"}, id="too-short"),
        pytest.param({"reason": "x" * 1001}, id="too-long"),
        pytest.param({"reason": CLEAR_REASON, "extra": 1}, id="unknown-field"),
    ],
)
def test_reason_is_required_and_validated(client, owner_headers, db_session, action, payload):
    response = client.post(f"{BASE}/{action}", json=payload, headers=owner_headers)
    assert response.status_code == 422
    assert owner_events(db_session) == []
    assert db_session.get(SystemState, 1).emergency_stop_active is True


@pytest.mark.parametrize("action", ["activate", "clear"])
def test_unauthenticated_cannot_change_state(client, db_session, action):
    response = client.post(f"{BASE}/{action}", json={"reason": CLEAR_REASON})
    assert response.status_code == 401
    assert owner_events(db_session) == []
    assert db_session.get(SystemState, 1).emergency_stop_active is True


@pytest.mark.parametrize("action", ["activate", "clear"])
def test_non_owner_cannot_change_state(client, db_session, action):
    headers = auth_header(make_token(sub=OTHER_USER_ID))
    response = client.post(f"{BASE}/{action}", json={"reason": CLEAR_REASON}, headers=headers)
    assert response.status_code == 403
    assert owner_events(db_session) == []
    assert db_session.get(SystemState, 1).emergency_stop_active is True


def test_failed_audit_write_rolls_back_state_change(app, owner_headers, db_session, monkeypatch):
    """If the audit record cannot be written, the stop state must not change."""
    from app.services import emergency_stop

    real_audit = emergency_stop.AuditLog

    def broken_audit(**kwargs):
        kwargs["actor_type"] = "invalid"  # violates the CHECK constraint
        return real_audit(**kwargs)

    monkeypatch.setattr(emergency_stop, "AuditLog", broken_audit)

    from fastapi.testclient import TestClient

    with TestClient(app, raise_server_exceptions=False) as c:
        response = c.post(f"{BASE}/clear", json={"reason": CLEAR_REASON}, headers=owner_headers)
    assert response.status_code == 500
    db_session.expire_all()
    assert db_session.get(SystemState, 1).emergency_stop_active is True
    assert owner_events(db_session) == []
