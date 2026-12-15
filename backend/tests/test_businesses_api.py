"""Owner-only Business API tests: auth, CRUD, validation, archiving, and atomic audits."""

import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text

from app.db.models import AuditLog, Business
from app.main import create_app
from tests.conftest import OTHER_USER_ID, auth_header, make_token


def test_business_endpoints_fail_closed_when_auth_unconfigured(make_settings, migrated_db):
    app = create_app(make_settings(auth_jwt_secret=None, owner_user_id=None))
    with TestClient(app) as client:
        assert client.get("/api/v1/businesses").status_code == 503
        assert (
            client.post("/api/v1/businesses", json={"name": "Acme", "slug": "acme"}).status_code
            == 503
        )
    app.state.engine.dispose()


def test_business_endpoints_reject_missing_and_non_owner_tokens(client):
    assert client.get("/api/v1/businesses").status_code == 401
    non_owner = auth_header(make_token(sub=OTHER_USER_ID))
    assert client.get("/api/v1/businesses", headers=non_owner).status_code == 403
    assert (
        client.post(
            "/api/v1/businesses",
            headers=non_owner,
            json={"name": "Acme", "slug": "acme"},
        ).status_code
        == 403
    )


def test_empty_business_list_returns_no_fake_data(client, owner_headers):
    res = client.get("/api/v1/businesses", headers=owner_headers)
    assert res.status_code == 200
    assert res.json() == []


def test_create_get_update_archive_business_and_audit_logs(client, owner_headers, db_session):
    create_res = client.post(
        "/api/v1/businesses",
        headers=owner_headers,
        json={
            "name": "North Star Studio",
            "slug": "north-star",
            "description": "Digital templates",
            "status": "active",
            "currency": "gbp",
            "monthly_budget_usd": "250.50",
        },
    )
    assert create_res.status_code == 201
    created = create_res.json()
    assert created["name"] == "North Star Studio"
    assert created["slug"] == "north-star"
    assert created["status"] == "active"
    assert created["currency"] == "GBP"
    assert created["monthly_budget_usd"] == "250.50"
    biz_id = created["id"]

    # Fetch single business
    get_res = client.get(f"/api/v1/businesses/{biz_id}", headers=owner_headers)
    assert get_res.status_code == 200
    assert get_res.json()["slug"] == "north-star"

    # Filter list by status
    assert len(client.get("/api/v1/businesses?status=active", headers=owner_headers).json()) == 1
    assert len(client.get("/api/v1/businesses?status=draft", headers=owner_headers).json()) == 0

    # Update business
    upd_res = client.patch(
        f"/api/v1/businesses/{biz_id}",
        headers=owner_headers,
        json={"monthly_budget_usd": "300.00", "status": "paused"},
    )
    assert upd_res.status_code == 200
    assert upd_res.json()["monthly_budget_usd"] == "300.00"
    assert upd_res.json()["status"] == "paused"

    # Archive business (preserves all audit logs)
    arch_res = client.patch(
        f"/api/v1/businesses/{biz_id}",
        headers=owner_headers,
        json={"status": "archived"},
    )
    assert arch_res.status_code == 200
    assert arch_res.json()["status"] == "archived"

    # Hard delete is not exposed
    assert client.delete(f"/api/v1/businesses/{biz_id}", headers=owner_headers).status_code == 405

    logs = (
        db_session.execute(
            select(AuditLog)
            .where(AuditLog.business_id == uuid.UUID(biz_id))
            .order_by(AuditLog.created_at.asc())
        )
        .scalars()
        .all()
    )
    assert [log.event_type for log in logs] == [
        "business.created",
        "business.updated",
        "business.archived",
    ]
    assert all(log.actor_type == "owner" for log in logs)


def test_duplicate_slug_returns_409(client, owner_headers):
    payload = {"name": "Alpha", "slug": "alpha"}
    assert client.post("/api/v1/businesses", headers=owner_headers, json=payload).status_code == 201
    dup = client.post("/api/v1/businesses", headers=owner_headers, json=payload)
    assert dup.status_code == 409


def test_unknown_business_returns_404(client, owner_headers):
    missing = uuid.uuid4()
    assert client.get(f"/api/v1/businesses/{missing}", headers=owner_headers).status_code == 404
    assert (
        client.patch(
            f"/api/v1/businesses/{missing}",
            headers=owner_headers,
            json={"name": "Nope"},
        ).status_code
        == 404
    )


@pytest.mark.parametrize(
    "payload",
    [
        {"name": "A", "slug": "valid"},  # name too short
        {"name": "Valid", "slug": "Invalid Slug!"},  # bad slug
        {"name": "Valid", "slug": "valid", "currency": "POUNDS"},  # bad currency
        {"name": "Valid", "slug": "valid", "monthly_budget_usd": "-1.00"},  # negative budget
        {"name": "Valid", "slug": "valid", "monthly_budget_usd": "10.123"},  # >2 decimals
        {"name": "Valid", "slug": "valid", "extra_field": "nope"},  # extra field forbidden
    ],
)
def test_invalid_business_payloads_rejected(client, owner_headers, payload):
    res = client.post("/api/v1/businesses", headers=owner_headers, json=payload)
    assert res.status_code == 422


def test_empty_patch_rejected(client, owner_headers):
    biz_id = client.post(
        "/api/v1/businesses", headers=owner_headers, json={"name": "Beta", "slug": "beta"}
    ).json()["id"]
    res = client.patch(f"/api/v1/businesses/{biz_id}", headers=owner_headers, json={})
    assert res.status_code == 422


def test_business_create_rolls_back_if_audit_insert_fails(app, db_session, owner_headers):
    # Break audit_logs inserts temporarily to prove atomicity of business + audit write.
    dialect = app.state.engine.dialect.name
    if dialect == "sqlite":
        db_session.execute(
            text(
                "CREATE TRIGGER fail_audit_insert BEFORE INSERT ON audit_logs "
                "BEGIN SELECT RAISE(ABORT, 'simulated audit failure'); END;"
            )
        )
    else:
        db_session.execute(
            text(
                "CREATE OR REPLACE FUNCTION fail_audit_insert_fn() RETURNS trigger AS $$ "
                "BEGIN RAISE EXCEPTION 'simulated audit failure'; END; $$ LANGUAGE plpgsql; "
                "CREATE TRIGGER fail_audit_insert BEFORE INSERT ON audit_logs "
                "FOR EACH ROW EXECUTE FUNCTION fail_audit_insert_fn();"
            )
        )
    db_session.commit()

    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            res = client.post(
                "/api/v1/businesses",
                headers=owner_headers,
                json={"name": "Atomic", "slug": "atomic-biz"},
            )
            assert res.status_code == 500

        remaining = db_session.execute(
            select(Business).where(Business.slug == "atomic-biz")
        ).scalar_one_or_none()
        assert remaining is None
    finally:
        if dialect == "sqlite":
            db_session.execute(text("DROP TRIGGER IF EXISTS fail_audit_insert"))
        else:
            db_session.execute(text("DROP TRIGGER IF EXISTS fail_audit_insert ON audit_logs"))
            db_session.execute(text("DROP FUNCTION IF EXISTS fail_audit_insert_fn()"))
        db_session.commit()
