"""Milestone 8: Portfolio Manager orchestration, background worker, spend caps,
loop prevention, approval-resume, business memory and the Marketing Agent.
"""

import base64
from datetime import datetime, timezone
from decimal import Decimal
from io import BytesIO
from pathlib import Path
import threading
from uuid import UUID

from fastapi.testclient import TestClient
import httpx
from PIL import Image
import pytest
from sqlalchemy import inspect, select

from app.agents.assignments import extract_assignment_decision
from app.agents.image_client import GeneratedImage, OpenAIImageClient
from app.agents.mock_client import OfflineMockModelClient
from app.agents.runtime import execute_task
from app.agents.worker import run_worker_loop, run_worker_once
from app.config import Settings
from app.db.models import AIUsageCost, AuditLog, BusinessMemory, Deliverable, Task
from app.db.scope import business_scope
from app.deliverables.generators.marketing_assets import (
    MarketingAssetsGenerator,
    validate_listing_markdown,
    validate_preview_png,
)
from app.main import create_app
from tests.conftest import JWT_SECRET, OWNER_ID


def _settings(db_url: str, storage_dir: Path, **overrides) -> Settings:
    values = dict(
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
    values.update(overrides)
    return Settings(**values)


def _clear_stop(tc: TestClient, headers) -> None:
    resp = tc.post(
        "/api/v1/system/emergency-stop/clear",
        headers=headers,
        json={"reason": "Owner cleared stop for Milestone 8 tests"},
    )
    assert resp.status_code == 200


def _business(tc: TestClient, headers, slug: str, status: str = "active") -> dict:
    resp = tc.post(
        "/api/v1/businesses",
        headers=headers,
        json={"name": f"Biz {slug}", "slug": slug, "status": status, "currency": "GBP"},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def _task(tc: TestClient, headers, biz_id: str, **body) -> dict:
    payload = {"title": "Research Excel job manager workbook", "task_type": "research", **body}
    resp = tc.post(f"/api/v1/businesses/{biz_id}/tasks", headers=headers, json=payload)
    assert resp.status_code == 201, resp.text
    return resp.json()


def _tick(tc: TestClient, headers, **body) -> dict:
    resp = tc.post("/api/v1/orchestrator/tick", headers=headers, json=body or None)
    assert resp.status_code == 200, resp.text
    return resp.json()


def _tasks(tc: TestClient, headers, biz_id: str) -> list[dict]:
    return tc.get(f"/api/v1/businesses/{biz_id}/tasks", headers=headers).json()


def _approve(tc: TestClient, headers, approval_id: str) -> None:
    resp = tc.post(
        f"/api/v1/approvals/{approval_id}/approve",
        headers=headers,
        json={"reason": "Owner reviewed and approved"},
    )
    assert resp.status_code == 200, resp.text


# --- 1. Schema ---------------------------------------------------------------


def test_migration_adds_lineage_columns_and_business_memory(app):
    insp = inspect(app.state.engine)
    cols = {c["name"] for c in insp.get_columns("tasks")}
    assert {"parent_task_id", "depends_on_task_id", "priority", "workflow_depth"} <= cols
    assert "business_memory" in insp.get_table_names()


def test_agent_runs_accepts_marketing_role(migrated_db, tmp_path, owner_headers):
    settings = _settings(migrated_db, tmp_path / "d")
    app = create_app(settings)
    with TestClient(app) as tc:
        _clear_stop(tc, owner_headers)
        biz = _business(tc, owner_headers, "mkt-role")
        task = _task(tc, owner_headers, biz["id"], title="Market the planner", task_type="marketing")
        resp = tc.post(
            f"/api/v1/businesses/{biz['id']}/tasks/{task['id']}/run",
            headers=owner_headers,
            json={"agent_role": "marketing"},
        )
        assert resp.status_code == 201, resp.text
        run = resp.json()
        assert run["agent_role"] == "marketing"
        assert run["status"] == "awaiting_approval"
    app.state.engine.dispose()


# --- 2. Assignment decision parsing -----------------------------------------


def test_assignment_parser_valid_reject_and_malformed():
    text = """ok
```task_assignments
{"decision": "proceed", "rationale": "Good gap", "assignments": [
  {"role": "product", "title": "Build it", "description": "d", "priority": 150, "depends_on": null},
  {"role": "marketing", "title": "Market it", "priority": 60, "depends_on": 0},
  {"role": "marketing", "title": "Forward ref", "depends_on": 5},
  {"role": "hacker", "title": "Nope"}
]}
```"""
    decision = extract_assignment_decision(text, max_assignments=5)
    assert decision is not None and decision.decision == "proceed"
    assert [a.role for a in decision.assignments] == ["product", "marketing", "marketing"]
    assert decision.assignments[0].priority == 100  # clamped
    assert decision.assignments[1].depends_on == 0
    assert decision.assignments[2].depends_on is None  # forward refs dropped (no cycles)

    capped = extract_assignment_decision(text, max_assignments=1)
    assert capped is not None and len(capped.assignments) == 1

    rejected = extract_assignment_decision(
        '```task_assignments\n{"decision": "reject", "rationale": "weak", '
        '"assignments": [{"role": "product", "title": "x y"}]}\n```',
        max_assignments=5,
    )
    assert rejected is not None and rejected.assignments == []

    assert extract_assignment_decision("no block", max_assignments=5) is None
    assert extract_assignment_decision("```task_assignments\n{bad json}\n```", max_assignments=5) is None
    assert (
        extract_assignment_decision(
            '```task_assignments\n{"decision": "maybe"}\n```', max_assignments=5
        )
        is None
    )


# --- 3. Marketing generator & QA --------------------------------------------


def test_marketing_generator_produces_listing_and_preview_that_pass_qa():
    gen = MarketingAssetsGenerator()
    files = gen.generate(
        {
            "title": "Client Tracker",
            "listing_title": "Client Tracker for Freelancers",
            "headline": "Track every client in one place",
            "seo_keywords": ["client tracker", "freelancer", "crm template", "spreadsheet"],
            "bullet_points": ["Simple setup", "Works offline"],
            "promo_copy": {"social_post": "New tracker", "email_subject": "Hi", "email_body": "Body"},
            "price": "19.00",
            "currency": "GBP",
        }
    )
    assert {f.variant for f in files} == {"listing", "preview_image"}
    for f in files:
        assert gen.validate(f)["passed"] is True, gen.validate(f)
    png = next(f for f in files if f.variant == "preview_image")
    img = Image.open(BytesIO(png.content_bytes))
    assert img.format == "PNG" and img.size == (1200, 900)
    assert png.metadata["image_source"] == "pillow_local"
    listing = next(f for f in files if f.variant == "listing").content_bytes.decode()
    assert "## SEO keywords" in listing and "client tracker" in listing


def test_marketing_qa_rejects_missing_keywords_fake_claims_and_bad_images():
    gen = MarketingAssetsGenerator()
    files = gen.generate({"title": "X Product", "seo_keywords": ["one"]})
    listing = next(f for f in files if f.variant == "listing")
    report = gen.validate(listing)
    assert report["passed"] is False
    assert any(c["name"] == "seo_keyword_count" and not c["passed"] for c in report["checks"])

    fake = b"# Title\n## Short description\n## Description\n5-star bestseller\n## Key benefits\n## SEO keywords\na, b, c\n## Promotional copy\n"
    assert validate_listing_markdown(fake)["passed"] is False

    assert validate_preview_png(b"not an image")["passed"] is False
    blank = BytesIO()
    Image.new("RGB", (1200, 900), (0, 0, 0)).save(blank, format="PNG")
    assert validate_preview_png(blank.getvalue())["passed"] is False


# --- 4. Full pipeline: Research -> PM -> Product -> Marketing -> Approval Inbox


def test_full_pipeline_pauses_at_approval_inbox_and_resumes(migrated_db, tmp_path, owner_headers):
    settings = _settings(migrated_db, tmp_path / "d")
    assert settings.standing_auto_handover_enabled is False
    app = create_app(settings)
    with TestClient(app) as tc:
        _clear_stop(tc, owner_headers)
        biz = _business(tc, owner_headers, "pipeline-a")
        other = _business(tc, owner_headers, "pipeline-b")
        research = _task(tc, owner_headers, biz["id"])

        # Tick 1: Research runs, Portfolio Manager evaluation task is queued.
        t1 = _tick(tc, owner_headers)
        assert t1["status"] == "ran" and t1["agent_role"] == "research"
        assert t1["run_status"] == "completed"
        assert len(t1["created_task_ids"]) == 1
        tasks = {t["id"]: t for t in _tasks(tc, owner_headers, biz["id"])}
        pm = tasks[t1["created_task_ids"][0]]
        assert pm["task_type"] == "portfolio_evaluation"
        assert pm["assigned_agent"] == "portfolio_manager"
        assert pm["parent_task_id"] == research["id"]
        assert pm["depends_on_task_id"] == research["id"]
        assert pm["workflow_depth"] == 1

        # Tick 2: Portfolio Manager evaluates, ranks and assigns -> plan waits for approval.
        t2 = _tick(tc, owner_headers)
        assert t2["agent_role"] == "portfolio_manager"
        assert len(t2["created_task_ids"]) == 2
        assert t2["approval_id"] is not None
        tasks = {t["id"]: t for t in _tasks(tc, owner_headers, biz["id"])}
        assert tasks[pm["id"]]["status"] == "awaiting_approval"
        product_id, marketing_id = t2["created_task_ids"]
        assert tasks[product_id]["assigned_agent"] == "product"
        assert tasks[product_id]["depends_on_task_id"] == pm["id"]
        assert tasks[product_id]["priority"] == 70
        assert tasks[marketing_id]["assigned_agent"] == "marketing"
        assert tasks[marketing_id]["depends_on_task_id"] == product_id
        assert tasks[marketing_id]["workflow_depth"] == 2

        # Nothing runs while the plan is waiting in the Approval Inbox.
        assert _tick(tc, owner_headers)["status"] == "idle"

        # Owner approves the plan -> PM task resumes (completed) -> Product runs.
        _approve(tc, owner_headers, t2["approval_id"])
        tasks = {t["id"]: t for t in _tasks(tc, owner_headers, biz["id"])}
        assert tasks[pm["id"]]["status"] == "completed"

        t4 = _tick(tc, owner_headers)
        assert t4["task_id"] == product_id and t4["agent_role"] == "product"
        assert t4["run_status"] == "awaiting_approval"

        # Marketing waits for the Product deliverables approval.
        assert _tick(tc, owner_headers)["status"] == "idle"
        delivs = tc.get(f"/api/v1/businesses/{biz['id']}/deliverables", headers=owner_headers).json()
        product_approval = {d["approval_id"] for d in delivs if d["generator_key"] == "excel_job_manager"}
        assert len(product_approval) == 1
        _approve(tc, owner_headers, product_approval.pop())

        # Marketing runs with the upstream Product output attached.
        t6 = _tick(tc, owner_headers)
        assert t6["task_id"] == marketing_id and t6["agent_role"] == "marketing"
        assert t6["run_status"] == "awaiting_approval"
        mkt_task = tc.get(
            f"/api/v1/businesses/{biz['id']}/tasks/{marketing_id}", headers=owner_headers
        ).json()
        assert f"[Upstream output: {product_id}]" in mkt_task["description"]

        delivs = tc.get(f"/api/v1/businesses/{biz['id']}/deliverables", headers=owner_headers).json()
        mkt = [d for d in delivs if d["generator_key"] == "marketing_assets"]
        assert {d["variant"] for d in mkt} == {"listing", "preview_image"}
        assert all(d["validation_status"] == "passed" for d in mkt)
        assert all(d["approval_status"] == "pending_approval" for d in mkt)
        png = next(d for d in mkt if d["variant"] == "preview_image")
        dl = tc.get(
            f"/api/v1/businesses/{biz['id']}/deliverables/{png['id']}/download",
            headers=owner_headers,
        )
        assert dl.status_code == 200
        assert Image.open(BytesIO(dl.content)).format == "PNG"

        # Final marketing assets are in the Approval Inbox; queue is then empty.
        pending = tc.get("/api/v1/approvals?status=pending", headers=owner_headers)
        if pending.status_code == 200:
            assert any(a["task_id"] == marketing_id for a in pending.json())
        assert _tick(tc, owner_headers)["status"] == "idle"

        # Business memory: one entry per agent stage, strictly per business.
        memory = tc.get(f"/api/v1/businesses/{biz['id']}/memory", headers=owner_headers).json()
        assert {m["category"] for m in memory} == {
            "research_finding",
            "portfolio_decision",
            "product_decision",
            "marketing_asset",
        }
        assert tc.get(f"/api/v1/businesses/{other['id']}/memory", headers=owner_headers).json() == []

        # Status endpoint reflects zero estimated spend in mock mode.
        status = tc.get("/api/v1/orchestrator/status", headers=owner_headers).json()
        assert Decimal(status["spent_today_usd"]) == Decimal("0")
        assert status["standing_auto_handover_enabled"] is False
    app.state.engine.dispose()


def test_standing_permission_auto_queues_internal_assignments(migrated_db, tmp_path, owner_headers):
    settings = _settings(migrated_db, tmp_path / "d", standing_auto_handover_enabled=True)
    app = create_app(settings)
    with TestClient(app) as tc:
        _clear_stop(tc, owner_headers)
        biz = _business(tc, owner_headers, "standing")
        _task(tc, owner_headers, biz["id"])
        _tick(tc, owner_headers)  # research
        t2 = _tick(tc, owner_headers)  # portfolio manager
        assert t2["approval_id"] is None
        assert len(t2["created_task_ids"]) == 2
        # Product runs immediately without a plan approval ...
        t3 = _tick(tc, owner_headers)
        assert t3["agent_role"] == "product"
        # ... but its deliverables (external-facing) still wait in the Approval Inbox.
        assert t3["run_status"] == "awaiting_approval"
        assert _tick(tc, owner_headers)["status"] == "idle"
    app.state.engine.dispose()


def test_rejecting_plan_cancels_task_and_dependants(migrated_db, tmp_path, owner_headers):
    settings = _settings(migrated_db, tmp_path / "d")
    app = create_app(settings)
    with TestClient(app) as tc:
        _clear_stop(tc, owner_headers)
        biz = _business(tc, owner_headers, "reject-plan")
        _task(tc, owner_headers, biz["id"])
        _tick(tc, owner_headers)
        t2 = _tick(tc, owner_headers)
        resp = tc.post(
            f"/api/v1/approvals/{t2['approval_id']}/reject",
            headers=owner_headers,
            json={"reason": "Not worth pursuing"},
        )
        assert resp.status_code == 200
        tasks = {t["id"]: t for t in _tasks(tc, owner_headers, biz["id"])}
        assert tasks[t2["task_id"]]["status"] == "cancelled"
        for child in t2["created_task_ids"]:
            assert tasks[child]["status"] == "cancelled"
        assert _tick(tc, owner_headers)["status"] == "idle"
    app.state.engine.dispose()


# --- 5. Spend caps, loop prevention, safety gates ---------------------------


def _seed_ai_cost(app, business_id: str, task_id: str, amount: str, when: datetime) -> None:
    session = app.state.session_factory()
    try:
        with business_scope(session, UUID(business_id)) as scoped:
            scoped.add(
                AIUsageCost(
                    business_id=UUID(business_id),
                    task_id=UUID(task_id),
                    provider="openai",
                    model="seed-model",
                    input_tokens=0,
                    output_tokens=0,
                    estimated_cost_usd=Decimal(amount),
                    recorded_at=when,
                )
            )
            session.commit()
    finally:
        session.close()


@pytest.mark.parametrize(
    "overrides,seed",
    [
        ({"daily_ai_cost_limit_usd": Decimal("1.00")}, "0.700000"),
        (
            {"daily_ai_cost_limit_usd": Decimal("5.00"), "monthly_ai_cost_limit_usd": Decimal("5.00")},
            "4.800000",
        ),
    ],
)
def test_daily_and_monthly_spend_caps_block_new_tasks(
    migrated_db, tmp_path, owner_headers, overrides, seed
):
    settings = _settings(migrated_db, tmp_path / "d", **overrides)
    app = create_app(settings)
    with TestClient(app) as tc:
        _clear_stop(tc, owner_headers)
        biz = _business(tc, owner_headers, "caps")
        task = _task(tc, owner_headers, biz["id"], cost_limit_usd="0.50")
        _seed_ai_cost(app, biz["id"], task["id"], seed, datetime.now(timezone.utc))

        result = _tick(tc, owner_headers)
        assert result["status"] == "spend_cap_reached"
        tasks = _tasks(tc, owner_headers, biz["id"])
        assert tasks[0]["status"] == "queued"  # untouched, will run when budget frees up
        status = tc.get("/api/v1/orchestrator/status", headers=owner_headers).json()
        assert Decimal(status["spent_today_usd"]) == Decimal(seed)
    app.state.engine.dispose()


def test_zero_daily_cap_disables_daily_limit_but_keeps_monthly_cap(
    migrated_db, tmp_path, owner_headers
):
    settings = _settings(
        migrated_db,
        tmp_path / "d",
        daily_ai_cost_limit_usd=Decimal("0"),
        monthly_ai_cost_limit_usd=Decimal("10.00"),
    )
    app = create_app(settings)
    with TestClient(app) as tc:
        _clear_stop(tc, owner_headers)
        biz = _business(tc, owner_headers, "no-daily-cap")
        task = _task(tc, owner_headers, biz["id"], cost_limit_usd="0.50")
        _seed_ai_cost(app, biz["id"], task["id"], "5.000000", datetime.now(timezone.utc))

        result = _tick(tc, owner_headers)
        assert result["status"] == "ran"
        status = tc.get("/api/v1/orchestrator/status", headers=owner_headers).json()
        assert Decimal(status["daily_limit_usd"]) == Decimal("0")
    app.state.engine.dispose()


def test_spend_cap_ignores_costs_outside_window(migrated_db, tmp_path, owner_headers):
    settings = _settings(migrated_db, tmp_path / "d", daily_ai_cost_limit_usd=Decimal("1.00"))
    app = create_app(settings)
    with TestClient(app) as tc:
        _clear_stop(tc, owner_headers)
        biz = _business(tc, owner_headers, "caps-window")
        task = _task(tc, owner_headers, biz["id"], cost_limit_usd="0.50")
        _seed_ai_cost(app, biz["id"], task["id"], "9.000000", datetime(2020, 1, 1, tzinfo=timezone.utc))
        assert _tick(tc, owner_headers)["status"] == "ran"
    app.state.engine.dispose()


def _business_with_budget(tc: TestClient, headers, slug: str, budget: str | None) -> dict:
    body = {"name": f"Biz {slug}", "slug": slug, "status": "active", "currency": "GBP"}
    if budget is not None:
        body["monthly_budget_usd"] = budget
    resp = tc.post("/api/v1/businesses", headers=headers, json=body)
    assert resp.status_code == 201, resp.text
    return resp.json()


def test_business_monthly_budget_blocks_only_that_business(migrated_db, tmp_path, owner_headers):
    settings = _settings(
        migrated_db,
        tmp_path / "d",
        daily_ai_cost_limit_usd=Decimal("100.00"),
        monthly_ai_cost_limit_usd=Decimal("1000.00"),
    )
    app = create_app(settings)
    with TestClient(app) as tc:
        _clear_stop(tc, owner_headers)
        capped = _business_with_budget(tc, owner_headers, "budget-capped", "1.00")
        free = _business_with_budget(tc, owner_headers, "budget-free", None)
        capped_task = _task(tc, owner_headers, capped["id"], cost_limit_usd="0.50", priority=90)
        free_task = _task(tc, owner_headers, free["id"], cost_limit_usd="0.50", priority=10)
        _seed_ai_cost(app, capped["id"], capped_task["id"], "0.700000", datetime.now(timezone.utc))

        # Higher-priority task of the over-budget business is skipped; the other runs.
        result = _tick(tc, owner_headers)
        assert result["status"] == "ran"
        assert result["task_id"] == free_task["id"]
        capped_tasks = {t["id"]: t for t in _tasks(tc, owner_headers, capped["id"])}
        assert capped_tasks[capped_task["id"]]["status"] == "queued"

        # Scoped to the capped business, the tick reports the business budget.
        result = _tick(tc, owner_headers, business_id=capped["id"])
        assert result["status"] == "spend_cap_reached"
        assert result["task_id"] == capped_task["id"]
        assert "Biz budget-capped" in result["message"]

        status = tc.get("/api/v1/orchestrator/status", headers=owner_headers).json()
        budgets = {b["business_id"]: b for b in status["business_budgets"]}
        assert Decimal(budgets[capped["id"]]["monthly_budget_usd"]) == Decimal("1.00")
        assert Decimal(budgets[capped["id"]]["spent_month_usd"]) == Decimal("0.7")
        assert Decimal(budgets[capped["id"]]["monthly_remaining_usd"]) == Decimal("0.3")
        assert budgets[capped["id"]]["budget_reached"] is False
        assert budgets[free["id"]]["monthly_budget_usd"] is None
        assert budgets[free["id"]]["monthly_remaining_usd"] is None
        assert budgets[free["id"]]["budget_reached"] is False
    app.state.engine.dispose()


def test_business_budget_reported_when_all_runnable_work_is_over_budget(
    migrated_db, tmp_path, owner_headers
):
    settings = _settings(migrated_db, tmp_path / "d")
    app = create_app(settings)
    with TestClient(app) as tc:
        _clear_stop(tc, owner_headers)
        biz = _business_with_budget(tc, owner_headers, "budget-spent", "1.00")
        task = _task(tc, owner_headers, biz["id"], cost_limit_usd="0.50")
        _seed_ai_cost(app, biz["id"], task["id"], "1.000000", datetime.now(timezone.utc))

        result = _tick(tc, owner_headers)
        assert result["status"] == "spend_cap_reached"
        assert result["business_id"] == biz["id"]
        assert _tasks(tc, owner_headers, biz["id"])[0]["status"] == "queued"
        status = tc.get("/api/v1/orchestrator/status", headers=owner_headers).json()
        (budget,) = [b for b in status["business_budgets"] if b["business_id"] == biz["id"]]
        assert budget["budget_reached"] is True
        assert Decimal(budget["monthly_remaining_usd"]) == Decimal("0")

        # Raising the business budget lets the task run.
        resp = tc.patch(
            f"/api/v1/businesses/{biz['id']}",
            headers=owner_headers,
            json={"monthly_budget_usd": "5.00"},
        )
        assert resp.status_code == 200, resp.text
        assert _tick(tc, owner_headers)["status"] == "ran"
    app.state.engine.dispose()


def test_long_over_budget_queue_does_not_starve_other_businesses(
    migrated_db, tmp_path, owner_headers, monkeypatch
):
    from app.agents import orchestrator

    monkeypatch.setattr(orchestrator, "CLAIM_CANDIDATE_BATCH", 2)
    settings = _settings(migrated_db, tmp_path / "d")
    app = create_app(settings)
    with TestClient(app) as tc:
        _clear_stop(tc, owner_headers)
        capped = _business_with_budget(tc, owner_headers, "budget-long", "1.00")
        free = _business_with_budget(tc, owner_headers, "budget-other", None)
        capped_tasks = [
            _task(tc, owner_headers, capped["id"], cost_limit_usd="0.50", priority=90)
            for _ in range(5)
        ]
        free_task = _task(tc, owner_headers, free["id"], cost_limit_usd="0.50", priority=1)
        _seed_ai_cost(app, capped["id"], capped_tasks[0]["id"], "1.000000", datetime.now(timezone.utc))

        result = _tick(tc, owner_headers)
        assert result["status"] == "ran"
        assert result["task_id"] == free_task["id"]
        # Remove the free business's work: everything left is over budget.
        tc.post(f"/api/v1/businesses/{free['id']}/pause", headers=owner_headers,
                json={"reason": "Pause other business for budget test"})
        result = _tick(tc, owner_headers)
        assert result["status"] == "spend_cap_reached"
        assert result["business_id"] == capped["id"]
    app.state.engine.dispose()


def test_business_budget_ignores_previous_months_and_financial_entries(
    migrated_db, tmp_path, owner_headers
):
    settings = _settings(migrated_db, tmp_path / "d")
    app = create_app(settings)
    with TestClient(app) as tc:
        _clear_stop(tc, owner_headers)
        biz = _business_with_budget(tc, owner_headers, "budget-window", "1.00")
        task = _task(tc, owner_headers, biz["id"], cost_limit_usd="0.50")
        _seed_ai_cost(app, biz["id"], task["id"], "9.000000", datetime(2020, 1, 1, tzinfo=timezone.utc))
        # A large ACTUAL expense must not count against the estimated AI budget.
        resp = tc.post(
            f"/api/v1/businesses/{biz['id']}/finance/entries",
            headers=owner_headers,
            json={
                "entry_type": "expense",
                "category": "software",
                "amount": "500.00",
                "currency": "GBP",
                "occurred_at": datetime.now(timezone.utc).isoformat(),
            },
        )
        assert resp.status_code == 201, resp.text
        assert _tick(tc, owner_headers)["status"] == "ran"
    app.state.engine.dispose()


def test_config_rejects_daily_cap_above_monthly(tmp_path):
    with pytest.raises(ValueError):
        _settings(
            f"sqlite:///{tmp_path / 'x.db'}",
            tmp_path,
            daily_ai_cost_limit_usd=Decimal("50"),
            monthly_ai_cost_limit_usd=Decimal("10"),
        )


def test_workflow_depth_cap_prevents_runaway_handovers(migrated_db, tmp_path, owner_headers):
    settings = _settings(migrated_db, tmp_path / "d", max_workflow_depth=1)
    app = create_app(settings)
    with TestClient(app) as tc:
        _clear_stop(tc, owner_headers)
        biz = _business(tc, owner_headers, "depth")
        _task(tc, owner_headers, biz["id"])
        assert len(_tick(tc, owner_headers)["created_task_ids"]) == 1  # PM at depth 1
        t2 = _tick(tc, owner_headers)  # PM assignments would be depth 2
        assert t2["created_task_ids"] == []
        assert t2["approval_id"] is None
        assert _tick(tc, owner_headers)["status"] == "idle"
    session = app.state.session_factory()
    try:
        events = session.execute(
            select(AuditLog.event_type).where(AuditLog.event_type == "orchestrator.loop_guard")
        ).scalars().all()
        assert events
    finally:
        session.close()
    app.state.engine.dispose()


def test_daily_agent_task_cap(migrated_db, tmp_path, owner_headers):
    settings = _settings(migrated_db, tmp_path / "d", max_agent_tasks_per_business_per_day=2)
    app = create_app(settings)
    with TestClient(app) as tc:
        _clear_stop(tc, owner_headers)
        biz = _business(tc, owner_headers, "daily-cap")
        _task(tc, owner_headers, biz["id"])
        _tick(tc, owner_headers)  # creates PM task (1 of 2)
        t2 = _tick(tc, owner_headers)
        assert len(t2["created_task_ids"]) == 1  # only 1 more allowed today
    app.state.engine.dispose()


def test_tick_blocked_by_emergency_stop_and_execution_lock(migrated_db, tmp_path, owner_headers):
    app = create_app(_settings(migrated_db, tmp_path / "d"))
    with TestClient(app) as tc:
        biz = _business(tc, owner_headers, "stopped")
        _task(tc, owner_headers, biz["id"])
        result = _tick(tc, owner_headers)  # emergency stop is active by default
        assert result["status"] == "blocked"
        assert "emergency stop" in result["message"].lower()
        assert _tasks(tc, owner_headers, biz["id"])[0]["status"] == "queued"
    app.state.engine.dispose()

    app2 = create_app(_settings(migrated_db, tmp_path / "d", agent_execution_enabled=False))
    with TestClient(app2) as tc:
        _clear_stop(tc, owner_headers)
        assert _tick(tc, owner_headers)["status"] == "blocked"
    app2.state.engine.dispose()


def test_paused_business_is_skipped_and_priority_orders_work(migrated_db, tmp_path, owner_headers):
    app = create_app(_settings(migrated_db, tmp_path / "d"))
    with TestClient(app) as tc:
        _clear_stop(tc, owner_headers)
        paused = _business(tc, owner_headers, "paused-biz")
        active = _business(tc, owner_headers, "active-biz")
        _task(tc, owner_headers, paused["id"], priority=100)
        tc.post(
            f"/api/v1/businesses/{paused['id']}/pause",
            headers=owner_headers,
            json={"reason": "Owner paused"},
        )
        low = _task(tc, owner_headers, active["id"], title="Low priority research", priority=10)
        high = _task(tc, owner_headers, active["id"], title="High priority research", priority=90)
        first = _tick(tc, owner_headers)
        assert first["task_id"] == high["id"]
        assert first["business_id"] == active["id"]
        assert _tasks(tc, owner_headers, paused["id"])[0]["status"] == "queued"
        assert low["id"] != first["task_id"]
    app.state.engine.dispose()


def test_task_dependency_must_be_in_same_business(migrated_db, tmp_path, owner_headers):
    app = create_app(_settings(migrated_db, tmp_path / "d"))
    with TestClient(app) as tc:
        a = _business(tc, owner_headers, "dep-a")
        b = _business(tc, owner_headers, "dep-b")
        task_a = _task(tc, owner_headers, a["id"])
        resp = tc.post(
            f"/api/v1/businesses/{b['id']}/tasks",
            headers=owner_headers,
            json={"title": "Cross dep", "task_type": "research", "depends_on_task_id": task_a["id"]},
        )
        assert resp.status_code == 404
        dependant = _task(tc, owner_headers, a["id"], title="Dependant", depends_on_task_id=task_a["id"])
        assert dependant["depends_on_task_id"] == task_a["id"]
    app.state.engine.dispose()


# --- 6. Background worker ----------------------------------------------------


def test_background_worker_runs_pipeline_until_approval_inbox(migrated_db, tmp_path, owner_headers):
    settings = _settings(
        migrated_db, tmp_path / "d", standing_auto_handover_enabled=True, worker_poll_interval_seconds=1
    )
    app = create_app(settings)
    with TestClient(app) as tc:
        _clear_stop(tc, owner_headers)
        biz = _business(tc, owner_headers, "worker-biz")
        _task(tc, owner_headers, biz["id"])

    once = run_worker_once(app.state.session_factory, settings)
    assert once.status == "ran" and once.agent_role == "research"

    results = []
    stop = threading.Event()

    def _collect(r):
        results.append(r)
        if r.status != "ran":
            stop.set()

    ticks = run_worker_loop(
        app.state.session_factory, settings, stop_event=stop, max_ticks=10, on_tick=_collect
    )
    assert ticks == len(results)
    assert [r.agent_role for r in results if r.status == "ran"] == ["portfolio_manager", "product"]
    assert results[-1].status == "idle"  # paused at the Approval Inbox

    session = app.state.session_factory()
    try:
        statuses = {t.task_type: t.status for t in session.execute(select(Task)).scalars()}
        assert statuses["product"] == "awaiting_approval"
        assert statuses["marketing"] == "queued"
        assert session.execute(select(BusinessMemory)).scalars().all()
    finally:
        session.close()
    app.state.engine.dispose()


def test_worker_requires_owner_user_id(migrated_db, tmp_path):
    settings = _settings(migrated_db, tmp_path / "d", owner_user_id=None)
    app = create_app(settings)
    result = None
    with pytest.raises(Exception):
        result = run_worker_once(app.state.session_factory, settings)
    assert result is None
    app.state.engine.dispose()


# --- 7. Optional OpenAI Image API (opt-in, cost tracked) --------------------


class _FakeImageClient:
    def __init__(self, cost: str):
        self.calls = 0
        self.cost = Decimal(cost)

    def generate(self, prompt: str) -> GeneratedImage:
        self.calls += 1
        buf = BytesIO()
        img = Image.new("RGB", (64, 48))
        for x in range(64):
            for y in range(48):
                img.putpixel((x, y), (x * 4 % 256, y * 5 % 256, 120))
        img.save(buf, format="PNG")
        return GeneratedImage(provider="openai", model="image-model-from-env", png_bytes=buf.getvalue(), estimated_cost_usd=self.cost)


def _marketing_task(app, settings, tc, headers, slug):
    _clear_stop(tc, headers)
    biz = _business(tc, headers, slug)
    task = _task(tc, headers, biz["id"], title="Market product: Planner", task_type="marketing", cost_limit_usd="0.50")
    return UUID(biz["id"]), UUID(task["id"])


@pytest.mark.parametrize("cost,expect_ai", [("0.040000", True), ("0.900000", False)])
def test_marketing_image_api_cost_tracked_and_bounded(migrated_db, tmp_path, owner_headers, cost, expect_ai):
    settings = _settings(migrated_db, tmp_path / "d", openai_image_generation_enabled=True, openai_image_cost_per_image_usd=Decimal(cost))
    app = create_app(settings)
    with TestClient(app) as tc:
        biz_id, task_id = _marketing_task(app, settings, tc, owner_headers, f"img-{str(expect_ai).lower()}")
    fake = _FakeImageClient(cost)
    session = app.state.session_factory()
    try:
        run = execute_task(
            session,
            settings,
            business_id=biz_id,
            task_id=task_id,
            agent_role="marketing",
            model_client=OfflineMockModelClient(),
            model_override="mock-marketing",
            image_client=fake,
        )
        assert run.status == "awaiting_approval"
        costs = session.execute(select(AIUsageCost).where(AIUsageCost.task_id == task_id)).scalars().all()
        image_costs = [c for c in costs if c.model == "image-model-from-env"]
        png = session.execute(
            select(Deliverable).where(Deliverable.variant == "preview_image", Deliverable.business_id == biz_id)
        ).scalar_one()
        if expect_ai:
            assert fake.calls == 1
            assert len(image_costs) == 1 and image_costs[0].estimated_cost_usd == Decimal(cost)
            assert run.total_estimated_cost_usd == Decimal(cost)
            assert png.metadata_json["image_source"] == "openai_image_api"
        else:
            assert fake.calls == 0  # would exceed the task cost limit -> local Pillow fallback
            assert image_costs == []
            assert png.metadata_json["image_source"] == "pillow_local"
        assert png.validation_status == "passed"
    finally:
        session.close()
    app.state.engine.dispose()


def test_image_api_not_used_unless_opted_in(migrated_db, tmp_path, owner_headers):
    settings = _settings(migrated_db, tmp_path / "d")
    app = create_app(settings)
    with TestClient(app) as tc:
        biz_id, task_id = _marketing_task(app, settings, tc, owner_headers, "img-off")
    fake = _FakeImageClient("0.01")
    session = app.state.session_factory()
    try:
        execute_task(
            session, settings, business_id=biz_id, task_id=task_id, agent_role="marketing",
            model_client=OfflineMockModelClient(), model_override="mock-marketing", image_client=fake,
        )
        assert fake.calls == 0
    finally:
        session.close()
    app.state.engine.dispose()


def test_openai_image_client_parses_b64_and_requires_model(tmp_path):
    png = BytesIO()
    Image.new("RGB", (8, 8), (10, 20, 30)).save(png, format="PNG")
    payload = {"data": [{"b64_json": base64.b64encode(png.getvalue()).decode()}]}
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["body"] = request.content.decode()
        return httpx.Response(200, json=payload)

    settings = _settings(
        f"sqlite:///{tmp_path / 'i.db'}", tmp_path, agent_provider="openai",
        openai_api_key="sk-test-not-real", openai_model_image="configured-image-model",
        openai_image_generation_enabled=True,
    )
    client = OpenAIImageClient(settings, transport=httpx.MockTransport(handler))
    result = client.generate("a prompt")
    assert seen["url"].endswith("/images/generations")
    assert "configured-image-model" in seen["body"]
    assert result.png_bytes == png.getvalue()
    assert result.estimated_cost_usd == Decimal("0.040000")

    from app.agents.models import ModelConfigurationError

    with pytest.raises(ModelConfigurationError):
        OpenAIImageClient(
            _settings(f"sqlite:///{tmp_path / 'j.db'}", tmp_path, agent_provider="openai", openai_api_key="sk-test-not-real")
        )
