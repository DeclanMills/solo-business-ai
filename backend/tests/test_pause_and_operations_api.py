"""Milestone 3 tests: per-business pause/resume, pause enforcement, products, and tasks."""

import uuid

from sqlalchemy import select

from app.db.models import AuditLog


def _create_biz(client, headers, slug: str, status: str = "active") -> str:
    res = client.post(
        "/api/v1/businesses",
        headers=headers,
        json={"name": f"Biz {slug}", "slug": slug, "status": status, "currency": "GBP"},
    )
    assert res.status_code == 201
    return res.json()["id"]


def test_business_pause_and_resume_with_audit_and_enforcement(client, owner_headers, db_session):
    biz_id = _create_biz(client, owner_headers, "pause-test", status="active")

    # Pause requires a non-empty reason (short reasons like "ok" are allowed)
    assert (
        client.post(
            f"/api/v1/businesses/{biz_id}/pause",
            headers=owner_headers,
            json={"reason": "   "},
        ).status_code
        == 422
    )

    paused = client.post(
        f"/api/v1/businesses/{biz_id}/pause",
        headers=owner_headers,
        json={"reason": "Pausing operations for owner review"},
    )
    assert paused.status_code == 200
    assert paused.json()["status"] == "paused"

    # While paused, operational writes (tasks, approvals) are blocked with 409
    assert (
        client.post(
            f"/api/v1/businesses/{biz_id}/tasks",
            headers=owner_headers,
            json={"title": "Research market", "task_type": "research"},
        ).status_code
        == 409
    )
    assert (
        client.post(
            f"/api/v1/businesses/{biz_id}/approvals",
            headers=owner_headers,
            json={"action_type": "publish", "summary": "Publish landing page"},
        ).status_code
        == 409
    )

    # Reads remain available while paused
    assert client.get(f"/api/v1/businesses/{biz_id}/tasks", headers=owner_headers).status_code == 200
    assert client.get(f"/api/v1/businesses/{biz_id}/products", headers=owner_headers).status_code == 200

    # Resume re-enables operational writes
    resumed = client.post(
        f"/api/v1/businesses/{biz_id}/resume",
        headers=owner_headers,
        json={"reason": "Owner review complete; resuming business"},
    )
    assert resumed.status_code == 200
    assert resumed.json()["status"] == "active"

    task_res = client.post(
        f"/api/v1/businesses/{biz_id}/tasks",
        headers=owner_headers,
        json={"title": "Research market", "task_type": "research"},
    )
    assert task_res.status_code == 201

    events = [
        row.event_type
        for row in db_session.execute(
            select(AuditLog)
            .where(AuditLog.business_id == uuid.UUID(biz_id))
            .order_by(AuditLog.created_at.asc())
        )
        .scalars()
        .all()
    ]
    assert events == ["business.created", "business.paused", "business.resumed", "task.created"]


def test_archived_business_blocks_pause_resume_and_mutations(client, owner_headers):
    biz_id = _create_biz(client, owner_headers, "archived-lock", status="archived")

    assert (
        client.post(
            f"/api/v1/businesses/{biz_id}/pause",
            headers=owner_headers,
            json={"reason": "Attempt to pause an archived business"},
        ).status_code
        == 409
    )
    assert (
        client.post(
            f"/api/v1/businesses/{biz_id}/resume",
            headers=owner_headers,
            json={"reason": "Attempt to resume an archived business"},
        ).status_code
        == 409
    )
    assert (
        client.post(
            f"/api/v1/businesses/{biz_id}/products",
            headers=owner_headers,
            json={"name": "Nope"},
        ).status_code
        == 409
    )


def test_products_crud_and_cross_business_isolation(client, owner_headers):
    biz_a = _create_biz(client, owner_headers, "prod-a")
    biz_b = _create_biz(client, owner_headers, "prod-b")

    created = client.post(
        f"/api/v1/businesses/{biz_a}/products",
        headers=owner_headers,
        json={"name": "Starter Pack", "unit_price": "29.99", "currency": "gbp", "status": "active"},
    )
    assert created.status_code == 201
    prod_id = created.json()["id"]
    assert created.json()["unit_price"] == "29.99"
    assert created.json()["currency"] == "GBP"

    # Visible under Business A, invisible (404) under Business B
    assert (
        client.get(f"/api/v1/businesses/{biz_a}/products/{prod_id}", headers=owner_headers).status_code
        == 200
    )
    assert (
        client.get(f"/api/v1/businesses/{biz_b}/products/{prod_id}", headers=owner_headers).status_code
        == 404
    )
    assert (
        client.patch(
            f"/api/v1/businesses/{biz_b}/products/{prod_id}",
            headers=owner_headers,
            json={"name": "Hijacked"},
        ).status_code
        == 404
    )

    # Update under Business A works
    upd = client.patch(
        f"/api/v1/businesses/{biz_a}/products/{prod_id}",
        headers=owner_headers,
        json={"unit_price": "34.50", "status": "paused"},
    )
    assert upd.status_code == 200
    assert upd.json()["unit_price"] == "34.50"
    assert upd.json()["status"] == "paused"


def test_tasks_crud_cross_business_product_rejected_and_cancel_audited(
    client, owner_headers, db_session
):
    biz_a = _create_biz(client, owner_headers, "task-a")
    biz_b = _create_biz(client, owner_headers, "task-b")

    prod_a = client.post(
        f"/api/v1/businesses/{biz_a}/products",
        headers=owner_headers,
        json={"name": "Widget A"},
    ).json()["id"]

    # Business B cannot create a task linked to Business A's product
    bad = client.post(
        f"/api/v1/businesses/{biz_b}/tasks",
        headers=owner_headers,
        json={"title": "Cross link", "task_type": "research", "product_id": prod_a},
    )
    assert bad.status_code == 404

    # Valid task under Business A
    task = client.post(
        f"/api/v1/businesses/{biz_a}/tasks",
        headers=owner_headers,
        json={
            "title": "Draft pricing",
            "task_type": "pricing",
            "product_id": prod_a,
            "cost_limit_usd": "1.50",
        },
    )
    assert task.status_code == 201
    task_id = task.json()["id"]
    assert task.json()["cost_limit_usd"] == "1.50"

    # Cancel task
    cancelled = client.patch(
        f"/api/v1/businesses/{biz_a}/tasks/{task_id}",
        headers=owner_headers,
        json={"status": "cancelled"},
    )
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "cancelled"

    events = [
        r.event_type
        for r in db_session.execute(
            select(AuditLog)
            .where(AuditLog.business_id == uuid.UUID(biz_a))
            .order_by(AuditLog.created_at.asc())
        )
        .scalars()
        .all()
    ]
    assert "task.cancelled" in events
