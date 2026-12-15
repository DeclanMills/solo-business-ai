"""Milestone 3 tests: approval inbox, gates, emergency-stop blocking, pause blocking, and idempotency."""

import uuid

from sqlalchemy import select

from app.auth.owner import Owner
from app.db.models import AuditLog
from app.services import approvals as approval_service
from app.services import emergency_stop
from tests.conftest import OWNER_ID


def _create_biz(client, headers, slug: str) -> str:
    return client.post(
        "/api/v1/businesses",
        headers=headers,
        json={"name": f"Biz {slug}", "slug": slug, "status": "active", "currency": "GBP"},
    ).json()["id"]


def test_approval_inbox_request_idempotency_approve_and_reject(client, owner_headers):
    biz_a = _create_biz(client, owner_headers, "appr-a")
    biz_b = _create_biz(client, owner_headers, "appr-b")

    # Request approval with idempotency_key -> 201
    req1 = client.post(
        f"/api/v1/businesses/{biz_a}/approvals",
        headers=owner_headers,
        json={
            "action_type": "publish_listing",
            "summary": "Publish product listing",
            "payload": {"sku": "A1"},
            "idempotency_key": "pub-a1-v1",
        },
    )
    assert req1.status_code == 201
    appr_a_id = req1.json()["id"]

    # Replaying with the same idempotency_key returns 200 and the same record (no duplicate)
    req2 = client.post(
        f"/api/v1/businesses/{biz_a}/approvals",
        headers=owner_headers,
        json={
            "action_type": "publish_listing",
            "summary": "Publish product listing",
            "payload": {"sku": "A1"},
            "idempotency_key": "pub-a1-v1",
        },
    )
    assert req2.status_code == 200
    assert req2.json()["id"] == appr_a_id

    # Second approval in Business B
    appr_b_id = client.post(
        f"/api/v1/businesses/{biz_b}/approvals",
        headers=owner_headers,
        json={"action_type": "send_email", "summary": "Send launch announcement"},
    ).json()["id"]

    # Owner inbox returns both across businesses, and supports filtering
    inbox_all = client.get("/api/v1/approvals", headers=owner_headers).json()
    assert len(inbox_all) == 2
    inbox_b = client.get(f"/api/v1/approvals?business_id={biz_b}", headers=owner_headers).json()
    assert [x["id"] for x in inbox_b] == [appr_b_id]

    # Approve A (idempotent on repeat approve)
    approved = client.post(
        f"/api/v1/approvals/{appr_a_id}/approve",
        headers=owner_headers,
        json={"reason": "Owner reviewed listing details and approved"},
    )
    assert approved.status_code == 200
    assert approved.json()["status"] == "approved"
    repeat_approve = client.post(
        f"/api/v1/approvals/{appr_a_id}/approve",
        headers=owner_headers,
        json={"reason": "Owner reviewed listing details and approved"},
    )
    assert repeat_approve.status_code == 200

    # Reject B, then confirm it cannot be approved or executed
    rejected = client.post(
        f"/api/v1/approvals/{appr_b_id}/reject",
        headers=owner_headers,
        json={"reason": "Copy needs revision before sending"},
    )
    assert rejected.status_code == 200
    assert rejected.json()["status"] == "rejected"
    assert (
        client.post(
            f"/api/v1/approvals/{appr_b_id}/approve",
            headers=owner_headers,
            json={"reason": "Attempting to approve a rejected request"},
        ).status_code
        == 409
    )
    assert client.post(f"/api/v1/approvals/{appr_b_id}/execute", headers=owner_headers).status_code == 409


def test_emergency_stop_blocks_approval_execution_and_writes_audit(
    client, owner_headers, db_session
):
    biz_id = _create_biz(client, owner_headers, "stop-gate")
    appr_id = client.post(
        f"/api/v1/businesses/{biz_id}/approvals",
        headers=owner_headers,
        json={"action_type": "publish", "summary": "Publish product"},
    ).json()["id"]

    # Pending approval cannot execute
    assert client.post(f"/api/v1/approvals/{appr_id}/execute", headers=owner_headers).status_code == 409

    # Approve it
    client.post(
        f"/api/v1/approvals/{appr_id}/approve",
        headers=owner_headers,
        json={"reason": "Owner approved for testing emergency stop gate"},
    )

    # Global emergency stop is ACTIVE by default -> execution MUST be blocked
    res = client.post(f"/api/v1/approvals/{appr_id}/execute", headers=owner_headers)
    assert res.status_code == 409
    assert "emergency stop" in res.json()["detail"].lower()

    # Check audit log recorded the block
    blocked_logs = (
        db_session.execute(
            select(AuditLog).where(
                AuditLog.target_id == appr_id,
                AuditLog.event_type == "approval.execution_blocked",
            )
        )
        .scalars()
        .all()
    )
    assert len(blocked_logs) == 1
    assert blocked_logs[0].details["reason_code"] == "emergency_stop"


def test_business_pause_and_capability_lock_block_approval_execution(
    client, owner_headers, db_session
):
    biz_id = _create_biz(client, owner_headers, "pause-gate")
    appr_id = client.post(
        f"/api/v1/businesses/{biz_id}/approvals",
        headers=owner_headers,
        json={"action_type": "publish", "summary": "Publish product"},
    ).json()["id"]
    client.post(
        f"/api/v1/approvals/{appr_id}/approve",
        headers=owner_headers,
        json={"reason": "Owner approved for pause gate verification"},
    )

    # Clear global emergency stop
    client.post(
        "/api/v1/system/emergency-stop/clear",
        headers=owner_headers,
        json={"reason": "Clearing stop to verify per-business pause gate"},
    )

    # Pause the business -> execution MUST be blocked by business pause
    client.post(
        f"/api/v1/businesses/{biz_id}/pause",
        headers=owner_headers,
        json={"reason": "Pausing this business before execution"},
    )
    res_paused = client.post(f"/api/v1/approvals/{appr_id}/execute", headers=owner_headers)
    assert res_paused.status_code == 409
    assert "paused" in res_paused.json()["detail"].lower()

    # Resume the business -> execution is STILL blocked because EXTERNAL_ACTIONS_ENABLED=false
    client.post(
        f"/api/v1/businesses/{biz_id}/resume",
        headers=owner_headers,
        json={"reason": "Resuming business to verify capability lock"},
    )
    res_locked = client.post(f"/api/v1/approvals/{appr_id}/execute", headers=owner_headers)
    assert res_locked.status_code == 409
    assert "external actions are disabled" in res_locked.json()["detail"].lower()


def test_idempotent_approval_execution_runs_side_effect_only_once(
    client, owner_headers, db_session, settings
):
    biz_id = _create_biz(client, owner_headers, "idem-exec")
    appr_id = uuid.UUID(
        client.post(
            f"/api/v1/businesses/{biz_id}/approvals",
            headers=owner_headers,
            json={"action_type": "internal_sync", "summary": "Sync catalog"},
        ).json()["id"]
    )
    owner = Owner(user_id=str(OWNER_ID))
    approval_service.approve_approval(
        db_session,
        owner=owner,
        approval_id=appr_id,
        reason="Owner approved idempotent execution test",
    )
    emergency_stop.clear(
        db_session, owner_id=owner.user_id, reason="Clear stop for unit test of idempotent execution"
    )

    # Use an unlocked settings copy ONLY inside this unit test (real config stays locked)
    unlocked = settings.model_copy(update={"external_actions_enabled": True})
    calls = 0

    def fake_executor(appr):
        nonlocal calls
        calls += 1
        return {"run": calls, "action": appr.action_type}

    first = approval_service.execute_approval(
        db_session, owner=owner, approval_id=appr_id, settings=unlocked, executor=fake_executor
    )
    assert first.already_executed is False
    assert first.approval.execution_status == "executed"
    assert first.approval.execution_result == {"run": 1, "action": "internal_sync"}
    assert calls == 1

    # Second call MUST NOT re-run executor and MUST return already_executed=True
    second = approval_service.execute_approval(
        db_session, owner=owner, approval_id=appr_id, settings=unlocked, executor=fake_executor
    )
    assert second.already_executed is True
    assert second.approval.execution_result == {"run": 1, "action": "internal_sync"}
    assert calls == 1

    exec_audits = (
        db_session.execute(
            select(AuditLog).where(
                AuditLog.target_id == str(appr_id),
                AuditLog.event_type == "approval.executed",
            )
        )
        .scalars()
        .all()
    )
    assert len(exec_audits) == 1
