from fastapi.testclient import TestClient

from app.main import create_app


def test_health_ok(client):
    response = client.get("/api/v1/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["database"] == "ok"
    assert set(body) == {"status", "version", "database"}


def test_health_needs_no_authentication(client):
    assert client.get("/api/v1/health").status_code == 200


def test_health_reports_unreachable_database(make_settings, tmp_path):
    missing_dir = tmp_path / "does-not-exist" / "db.sqlite"
    app = create_app(make_settings(database_url=f"sqlite:///{missing_dir}"))
    with TestClient(app) as c:
        response = c.get("/api/v1/health")
    assert response.status_code == 503
    assert response.json()["status"] == "degraded"
    assert response.json()["database"] == "unavailable"


def test_docs_disabled_in_production(make_settings, monkeypatch):
    # Build a production-shaped Settings without contacting a real database.
    settings = make_settings()
    object.__setattr__(settings, "app_env", "production")
    app = create_app(settings)
    with TestClient(app) as c:
        assert c.get("/docs").status_code == 404
        assert c.get("/openapi.json").status_code == 404
