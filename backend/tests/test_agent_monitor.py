"""AI Command Centre monitoring endpoint: rank order, live state and real stats."""

from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from tests.conftest import JWT_SECRET, OWNER_ID

RANKED = ["portfolio_manager", "finance", "growth", "research", "product", "marketing", "website"]


def _settings(db_url: str, storage_dir: Path) -> Settings:
    return Settings(
        _env_file=None,
        app_env="test",
        database_url=db_url,
        auth_jwt_secret=JWT_SECRET,
        owner_user_id=OWNER_ID,
        agent_provider="mock",
        agent_execution_enabled=True,
        external_actions_enabled=False,
        deliverables_storage_dir=str(storage_dir),
    )


def test_overview_requires_owner(migrated_db, tmp_path):
    app = create_app(_settings(migrated_db, tmp_path / "d"))
    with TestClient(app) as tc:
        assert tc.get("/api/v1/agents/overview").status_code == 401
    app.state.engine.dispose()


def test_overview_empty_state_is_honest(migrated_db, tmp_path, owner_headers):
    app = create_app(_settings(migrated_db, tmp_path / "d"))
    with TestClient(app) as tc:
        data = tc.get("/api/v1/agents/overview", headers=owner_headers).json()
        assert [a["role"] for a in data["agents"]] == RANKED
        assert [a["rank"] for a in data["agents"]] == [1, 2, 3, 4, 5, 6, 7]
        assert data["agents"][0]["reports_to"] is None
        assert all(a["reports_to"] == "portfolio_manager" for a in data["agents"][1:])
        # Emergency stop is active by default -> every agent shows stopped.
        assert data["system"]["emergency_stop_active"] is True
        assert {a["state"] for a in data["agents"]} == {"stopped"}
        for a in data["agents"]:
            assert a["runs_7d"] == 0 and a["success_rate_7d_pct"] is None and a["last_run"] is None
        assert data["recent_runs"] == []
        assert data["system"]["last_agent_activity_at"] is None
        fin = data["agents"][1]
        assert fin["provider"] == "deterministic" and fin["model"] == "finance-report-v1"
    app.state.engine.dispose()


def test_overview_reflects_real_runs_queue_and_approvals(migrated_db, tmp_path, owner_headers):
    app = create_app(_settings(migrated_db, tmp_path / "d"))
    with TestClient(app) as tc:
        tc.post(
            "/api/v1/system/emergency-stop/clear", headers=owner_headers, json={"reason": "go"}
        )
        biz = tc.post(
            "/api/v1/businesses",
            headers=owner_headers,
            json={"name": "Monitor Co", "slug": "monitor-co", "status": "active", "currency": "GBP"},
        ).json()
        for body in (
            {"title": "Research planners", "task_type": "research"},
            {"title": "Monthly finance review", "task_type": "finance"},
        ):
            assert tc.post(
                f"/api/v1/businesses/{biz['id']}/tasks", headers=owner_headers, json=body
            ).status_code == 201

        before = tc.get("/api/v1/agents/overview", headers=owner_headers).json()
        by_role = {a["role"]: a for a in before["agents"]}
        assert by_role["research"]["state"] == "queued" and by_role["research"]["queued_count"] == 1
        assert by_role["product"]["state"] == "idle"

        # Research -> PM (queued); PM -> plan awaiting approval; finance runs.
        for _ in range(3):
            tc.post("/api/v1/orchestrator/tick", headers=owner_headers)

        data = tc.get("/api/v1/agents/overview", headers=owner_headers).json()
        by_role = {a["role"]: a for a in data["agents"]}
        assert by_role["research"]["runs_7d"] == 1
        assert by_role["research"]["success_rate_7d_pct"] == "100.0"
        assert by_role["research"]["last_run"]["business_name"] == "Monitor Co"
        assert by_role["finance"]["runs_7d"] == 1
        assert by_role["finance"]["estimated_cost_month_usd"] in ("0", "0.000000", "0E-6")
        pm = by_role["portfolio_manager"]
        assert pm["state"] == "awaiting_approval" and pm["awaiting_approval_count"] == 1
        assert pm["current_tasks"][0]["status"] == "awaiting_approval"
        assert by_role["product"]["queued_count"] == 1
        assert data["system"]["pending_approvals"] >= 1
        assert len(data["recent_runs"]) == 3
        assert data["system"]["last_agent_activity_at"] is not None
    app.state.engine.dispose()
