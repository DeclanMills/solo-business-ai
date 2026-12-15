"""Milestone 9: general generators (PDF, HTML landing page, spreadsheet builder),
the deterministic Finance Agent and the Growth Agent -> Portfolio Manager flow.
"""

import csv
from datetime import datetime, timezone
from decimal import Decimal
from io import BytesIO, StringIO
from pathlib import Path
from uuid import UUID

from fastapi.testclient import TestClient
from openpyxl import load_workbook
import pytest
from sqlalchemy import inspect, select

from app.agents.growth import extract_growth_proposals, render_proposals_for_pm
from app.config import Settings
from app.db.models import AgentRun, AIUsageCost, BusinessMemory, Task
from app.db.scope import business_scope
from app.deliverables.common import DeliverableSpecError
from app.deliverables.registry import get_default_registry
from app.main import create_app
from app.services.finance_agent import month_window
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
        json={"reason": "Owner cleared stop for Milestone 9 tests"},
    )
    assert resp.status_code == 200


def _business(tc: TestClient, headers, slug: str, budget: str | None = None, currency="GBP") -> dict:
    body = {"name": f"Biz {slug}", "slug": slug, "status": "active", "currency": currency}
    if budget is not None:
        body["monthly_budget_usd"] = budget
    resp = tc.post("/api/v1/businesses", headers=headers, json=body)
    assert resp.status_code == 201, resp.text
    return resp.json()


def _entry(tc, headers, biz_id, entry_type, amount, *, currency="GBP", category="sales",
           when: datetime | None = None, description=None) -> None:
    when = when or datetime.now(timezone.utc)
    resp = tc.post(
        f"/api/v1/businesses/{biz_id}/finance/entries",
        headers=headers,
        json={
            "entry_type": entry_type,
            "amount": amount,
            "currency": currency,
            "category": category,
            "occurred_at": when.isoformat(),
            "description": description,
        },
    )
    assert resp.status_code == 201, resp.text


def _seed_ai_cost(app, business_id: str, amount: str, when: datetime | None = None) -> None:
    session = app.state.session_factory()
    try:
        with business_scope(session, UUID(business_id)) as scoped:
            scoped.add(
                AIUsageCost(
                    business_id=UUID(business_id),
                    provider="openai",
                    model="seed-model",
                    input_tokens=0,
                    output_tokens=0,
                    estimated_cost_usd=Decimal(amount),
                    recorded_at=when or datetime.now(timezone.utc),
                )
            )
            session.commit()
    finally:
        session.close()


def _tick(tc: TestClient, headers) -> dict:
    resp = tc.post("/api/v1/orchestrator/tick", headers=headers)
    assert resp.status_code == 200, resp.text
    return resp.json()


# --- 1. Generators -------------------------------------------------------------


class _Result:
    def __init__(self, f, report):
        self.content = f.content_bytes
        self.variant = f.variant
        self.passed = report["passed"]
        self.report = report


def _gen(key: str, context: dict) -> list[_Result]:
    gen = get_default_registry().get(key)
    return [_Result(f, gen.validate(f)) for f in gen.generate(context)]


def test_registry_lists_new_general_generators():
    keys = {g["key"] for g in get_default_registry().list_generators()}
    assert {"pdf_document", "html_landing_page", "spreadsheet_builder"} <= keys


def test_pdf_document_generates_valid_pdf_that_passes_qa():
    results = _gen(
        "pdf_document",
        {
            "title": "Beginner Budget Guide",
            "subtitle": "Plan your first month",
            "author": "Acme",
            "sections": [
                {"heading": "Start here", "paragraphs": ["Write down your income."], "bullets": ["Rent", "Food"]},
                {"heading": "Review", "paragraphs": ["Check weekly."]},
            ],
        },
    )
    assert results
    for r in results:
        assert r.content.startswith(b"%PDF-")
        assert r.passed, r.report


def test_pdf_document_qa_flags_fake_claims():
    results = _gen(
        "pdf_document",
        {
            "title": "Guide",
            "sections": [{"heading": "Intro", "paragraphs": ["Join 10,000 happy customers with 5-star reviews!"]}],
        },
    )
    assert any(not r.passed for r in results)


def test_html_landing_page_is_self_contained_and_rejects_unsafe_urls():
    ok = _gen(
        "html_landing_page",
        {
            "title": "Budget Planner",
            "headline": "Plan your money in 10 minutes",
            "benefits": ["Simple", "Printable"],
            "cta_text": "Buy now",
            "cta_url": "https://example.com/buy",
        },
    )
    html = ok[0].content.decode("utf-8")
    assert "<script" not in html.lower()
    assert ok[0].passed, ok[0].report

    injected = _gen(
        "html_landing_page",
        {"title": "X", "headline": "<script>alert(1)</script>", "cta_url": "javascript:alert(1)"},
    )
    html = injected[0].content.decode("utf-8")
    assert "<script>" not in html
    assert "javascript:" not in html


def test_spreadsheet_builder_builds_blank_and_example_workbooks():
    results = _gen(
        "spreadsheet_builder",
        {
            "title": "Content Calendar",
            "currency": "GBP",
            "sheets": [
                {
                    "name": "Plan",
                    "columns": [
                        {"header": "Topic", "type": "text"},
                        {"header": "Status", "type": "choice", "options": ["Idea", "Done"]},
                        {"header": "Hours", "type": "number"},
                        {"header": "Rate", "type": "currency"},
                        {"header": "Cost", "type": "formula", "formula": "=C{row}*D{row}"},
                    ],
                    "rows": [["=HYPERLINK(\"http://evil\")", "Idea", 2, 10]],
                    "blank_rows": 10,
                    "totals": True,
                }
            ],
        },
    )
    variants = {r.variant for r in results}
    assert {"blank", "worked_example"} <= variants
    for r in results:
        assert r.passed, r.report
        wb = load_workbook(BytesIO(r.content))
        assert "About" in wb.sheetnames and "Plan" in wb.sheetnames
    example = next(r for r in results if r.variant == "worked_example")
    ws = load_workbook(BytesIO(example.content))["Plan"]
    # User data that looks like a formula is stored as inert text.
    assert ws["A2"].data_type == "s"
    assert ws["E2"].data_type == "f"


@pytest.mark.parametrize(
    "formula",
    ["=B{row}*C5", "=WEBSERVICE(\"http://x\")", "=Sheet2!A{row}", "=INDIRECT(A{row})"],
)
def test_spreadsheet_builder_rejects_unsafe_formulas(formula):
    with pytest.raises(DeliverableSpecError):
        _gen(
            "spreadsheet_builder",
            {
                "title": "Bad",
                "sheets": [
                    {"name": "S", "columns": [{"header": "A", "type": "number"},
                                               {"header": "F", "type": "formula", "formula": formula}]}
                ],
            },
        )


def test_generate_endpoint_returns_422_for_invalid_spreadsheet(migrated_db, tmp_path, owner_headers):
    app = create_app(_settings(migrated_db, tmp_path / "d"))
    with TestClient(app) as tc:
        biz = _business(tc, owner_headers, "gen-bad")
        resp = tc.post(
            f"/api/v1/businesses/{biz['id']}/deliverables/generate",
            headers=owner_headers,
            json={
                "generator_key": "spreadsheet_builder",
                "title": "Bad sheet",
                "context": {"sheets": [{"name": "S", "columns": [
                    {"header": "F", "type": "formula", "formula": "=WEBSERVICE(\"x\")"}]}]},
            },
        )
        assert resp.status_code == 422, resp.text
    app.state.engine.dispose()


# --- 2. Finance Agent maths ----------------------------------------------------


def test_month_window_handles_december_and_rejects_bad_month():
    start, end = month_window(month="2026-12")
    assert start == datetime(2026, 12, 1, tzinfo=timezone.utc)
    assert end == datetime(2027, 1, 1, tzinfo=timezone.utc)
    with pytest.raises(ValueError):
        month_window(month="December")


def test_finance_report_exact_decimal_pnl_margins_and_separation(migrated_db, tmp_path, owner_headers):
    settings = _settings(migrated_db, tmp_path / "d", finance_fx_rates_to_usd="GBP:1.25")
    app = create_app(settings)
    with TestClient(app) as tc:
        biz = _business(tc, owner_headers, "fin-a", budget="10.00")
        _entry(tc, owner_headers, biz["id"], "revenue", "0.10")
        _entry(tc, owner_headers, biz["id"], "revenue", "0.20")
        _entry(tc, owner_headers, biz["id"], "revenue", "99.70")
        _entry(tc, owner_headers, biz["id"], "expense", "25.00", category="hosting")
        _entry(tc, owner_headers, biz["id"], "expense", "5.00", category="fees")
        # An entry from an earlier month only appears in the all-time totals.
        _entry(tc, owner_headers, biz["id"], "revenue", "50.00",
               when=datetime(2020, 1, 15, tzinfo=timezone.utc))
        _seed_ai_cost(app, biz["id"], "2.500000")

        rep = tc.get(f"/api/v1/businesses/{biz['id']}/finance/report", headers=owner_headers)
        assert rep.status_code == 200, rep.text
        r = rep.json()
        [gbp] = r["actual"]["period_by_currency"]
        assert gbp["revenue"] == "100.00"  # exact: 0.10 + 0.20 + 99.70
        assert gbp["expenses"] == "30.00"
        assert gbp["net"] == "70.00"
        assert gbp["net_margin_pct"] == "70.00"
        assert gbp["expenses_by_category"] == {"fees": "5.00", "hosting": "25.00"}
        [gbp_all] = r["actual"]["all_time_by_currency"]
        assert gbp_all["revenue"] == "150.00"

        # Estimated AI usage is kept apart from actuals.
        assert Decimal(r["estimated_ai_usage"]["period_usd"]) == Decimal("2.5")
        assert r["estimated_ai_usage"]["monthly_budget_used_pct"] == "25.00"
        ratio = r["ai_spend_to_revenue"]["period"]
        assert ratio["available"] is True
        assert ratio["revenue_usd_equivalent"] == "125.00"
        assert ratio["ratio_pct"] == "2.00"
        assert r["alerts"] == []

        # Historical month view.
        old = tc.get(
            f"/api/v1/businesses/{biz['id']}/finance/report?month=2020-01", headers=owner_headers
        ).json()
        assert old["actual"]["period_by_currency"][0]["revenue"] == "50.00"
        assert old["estimated_ai_usage"]["monthly_budget_used_pct"] is None
        assert tc.get(
            f"/api/v1/businesses/{biz['id']}/finance/report?month=2020-13", headers=owner_headers
        ).status_code == 422
    app.state.engine.dispose()


def test_finance_alerts_budget_loss_ratio_and_missing_fx(migrated_db, tmp_path, owner_headers):
    settings = _settings(migrated_db, tmp_path / "d")  # no FX rates configured
    app = create_app(settings)
    with TestClient(app) as tc:
        biz = _business(tc, owner_headers, "fin-b", budget="1.00")
        _entry(tc, owner_headers, biz["id"], "revenue", "10.00")
        _entry(tc, owner_headers, biz["id"], "expense", "15.00", category="ads")
        _seed_ai_cost(app, biz["id"], "0.850000")
        r = tc.get(f"/api/v1/businesses/{biz['id']}/finance/report", headers=owner_headers).json()
        codes = {a["code"] for a in r["alerts"]}
        assert "business_ai_budget_high" in codes
        assert "net_loss" in codes
        ratio = r["ai_spend_to_revenue"]["period"]
        assert ratio["available"] is False and "GBP" in ratio["reason"]

        _seed_ai_cost(app, biz["id"], "0.200000")
        r = tc.get(f"/api/v1/businesses/{biz['id']}/finance/report", headers=owner_headers).json()
        assert r["alerts"][0]["code"] == "business_ai_budget_reached"
        assert r["alerts"][0]["severity"] == "critical"

    settings2 = _settings(migrated_db, tmp_path / "d", finance_fx_rates_to_usd="GBP:1")
    app2 = create_app(settings2)
    with TestClient(app2) as tc:
        r = tc.get(f"/api/v1/businesses/{biz['id']}/finance/report", headers=owner_headers).json()
        # 1.05 USD of AI spend on 10.00 revenue = 10.50% (< 25% default threshold)
        assert r["ai_spend_to_revenue"]["period"]["ratio_pct"] == "10.50"
        assert "ai_spend_ratio_high" not in {a["code"] for a in r["alerts"]}
    app.state.engine.dispose()
    app2.state.engine.dispose()


def test_config_rejects_bad_fx_rates(tmp_path):
    with pytest.raises(Exception):
        _settings("sqlite:///x.db", tmp_path, finance_fx_rates_to_usd="GBP=1.2")
    with pytest.raises(Exception):
        _settings("sqlite:///x.db", tmp_path, finance_fx_rates_to_usd="GBP:-1")
    s = _settings("sqlite:///x.db", tmp_path, finance_fx_rates_to_usd="gbp:1.27, EUR:1.08")
    assert s.fx_rates_to_usd["GBP"] == Decimal("1.27")
    assert s.fx_rates_to_usd["EUR"] == Decimal("1.08")
    assert s.fx_rates_to_usd["USD"] == Decimal("1")  # USD always converts 1:1


def test_accounting_csv_contains_actual_entries_only_and_is_formula_safe(
    migrated_db, tmp_path, owner_headers
):
    app = create_app(_settings(migrated_db, tmp_path / "d"))
    with TestClient(app) as tc:
        biz = _business(tc, owner_headers, "fin-csv")
        _entry(tc, owner_headers, biz["id"], "revenue", "12.34", description="=HYPERLINK(\"x\")")
        _entry(tc, owner_headers, biz["id"], "expense", "2.00", category="fees")
        _seed_ai_cost(app, biz["id"], "9.000000")
        resp = tc.get(f"/api/v1/businesses/{biz['id']}/finance/export.csv", headers=owner_headers)
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/csv")
        assert "fin-csv_accounting_all.csv" in resp.headers["content-disposition"]
        rows = list(csv.DictReader(StringIO(resp.text)))
        assert len(rows) == 2  # AI estimates are never exported as accounting entries
        by_type = {r["entry_type"]: r for r in rows}
        assert by_type["revenue"]["signed_amount"] == "12.34"
        assert by_type["expense"]["signed_amount"] == "-2.00"
        assert by_type["revenue"]["description"].startswith("'=")
        assert "seed-model" not in resp.text
    app.state.engine.dispose()


def test_finance_endpoints_are_business_isolated_and_owner_only(migrated_db, tmp_path, owner_headers):
    app = create_app(_settings(migrated_db, tmp_path / "d"))
    with TestClient(app) as tc:
        a = _business(tc, owner_headers, "iso-a")
        b = _business(tc, owner_headers, "iso-b")
        _entry(tc, owner_headers, a["id"], "revenue", "40.00")
        rb = tc.get(f"/api/v1/businesses/{b['id']}/finance/report", headers=owner_headers).json()
        assert rb["actual"]["period_by_currency"] == []
        assert rb["has_actual_data"] is False
        assert tc.get(f"/api/v1/businesses/{a['id']}/finance/report").status_code == 401
        assert tc.get("/api/v1/portfolio/finance/report").status_code == 401

        port = tc.get("/api/v1/portfolio/finance/report", headers=owner_headers).json()
        assert {x["business_name"] for x in port["businesses"]} == {"Biz iso-a", "Biz iso-b"}
        assert port["actual_period_totals_by_currency"][0]["revenue"] == "40.00"
    app.state.engine.dispose()


# --- 3. Finance Agent task (deterministic, free) --------------------------------


def test_finance_task_runs_deterministically_without_model_or_cost(migrated_db, tmp_path, owner_headers):
    # Live provider configured but no key: the finance role must still never call it.
    settings = _settings(migrated_db, tmp_path / "d", daily_ai_cost_limit_usd="0.01",
                         monthly_ai_cost_limit_usd="0.01")
    app = create_app(settings)
    with TestClient(app) as tc:
        _clear_stop(tc, owner_headers)
        biz = _business(tc, owner_headers, "fin-task", budget="0.01")
        _entry(tc, owner_headers, biz["id"], "revenue", "20.00")
        # Spend already at the business budget: AI roles would be blocked, finance is free.
        _seed_ai_cost(app, biz["id"], "0.010000")
        task = tc.post(
            f"/api/v1/businesses/{biz['id']}/tasks",
            headers=owner_headers,
            json={"title": "Monthly finance review", "task_type": "finance", "assigned_agent": "finance"},
        ).json()
        t = _tick(tc, owner_headers)
        assert t["status"] == "ran", t
        assert t["agent_role"] == "finance" and t["run_status"] == "completed"
        assert t["created_task_ids"] == []

        session = app.state.session_factory()
        try:
            with business_scope(session, UUID(biz["id"])) as scoped:
                run = session.execute(
                    scoped.select(AgentRun).where(AgentRun.task_id == UUID(task["id"]))
                ).scalar_one()
                assert run.provider == "deterministic"
                assert run.model == "finance-report-v1"
                assert run.total_estimated_cost_usd == Decimal("0")
                assert "revenue 20.00" in run.output_summary
                ai_rows = session.execute(
                    scoped.select(AIUsageCost).where(AIUsageCost.task_id == UUID(task["id"]))
                ).scalars().all()
                assert ai_rows == []
                mem = session.execute(scoped.select(BusinessMemory)).scalars().all()
                assert {m.category for m in mem} == {"finance_report"}
        finally:
            session.close()
    app.state.engine.dispose()


# --- 4. Growth Agent -> Portfolio Manager ---------------------------------------


def test_growth_proposal_parser_is_strict():
    text = """notes
```growth_proposals
{"summary": "No revenue yet.", "proposals": [
  {"type": "bundle", "title": "Bundle A+B", "rationale": "r", "evidence": "e", "priority": 500},
  {"type": "hack_the_planet", "title": "Bad type"},
  {"type": "product_v2", "title": "x"},
  "nonsense"
]}
```"""
    parsed = extract_growth_proposals(text)
    assert parsed is not None
    assert [p.title for p in parsed.proposals] == ["Bundle A+B"]
    assert parsed.proposals[0].priority == 100
    assert "Bundle A+B" in render_proposals_for_pm(parsed)
    assert extract_growth_proposals("no block") is None
    assert extract_growth_proposals("```growth_proposals\n{bad json}\n```") is None


def test_growth_review_hands_proposals_to_portfolio_manager(migrated_db, tmp_path, owner_headers):
    app = create_app(_settings(migrated_db, tmp_path / "d"))
    with TestClient(app) as tc:
        _clear_stop(tc, owner_headers)
        biz = _business(tc, owner_headers, "growth-a")
        growth = tc.post(
            f"/api/v1/businesses/{biz['id']}/tasks",
            headers=owner_headers,
            json={"title": "Growth review", "task_type": "growth", "assigned_agent": "growth"},
        ).json()

        t1 = _tick(tc, owner_headers)
        assert t1["agent_role"] == "growth" and t1["run_status"] == "completed"
        assert len(t1["created_task_ids"]) == 1
        pm = tc.get(
            f"/api/v1/businesses/{biz['id']}/tasks/{t1['created_task_ids'][0]}", headers=owner_headers
        ).json()
        assert pm["assigned_agent"] == "portfolio_manager"
        assert pm["task_type"] == "portfolio_evaluation"
        assert pm["parent_task_id"] == growth["id"]
        assert pm["title"].startswith("Evaluate & assign: growth proposals (1)")
        # Honest mock: no revenue recorded, so it asks for demand validation.
        assert "research_request" in pm["description"]
        assert "Validate demand" in pm["description"]

        # The PM (only dispatcher) decides; its plan waits for owner approval.
        t2 = _tick(tc, owner_headers)
        assert t2["agent_role"] == "portfolio_manager"
        assert t2["approval_id"] is not None
        [new_id] = t2["created_task_ids"]
        new_task = tc.get(f"/api/v1/businesses/{biz['id']}/tasks/{new_id}", headers=owner_headers).json()
        assert new_task["assigned_agent"] == "research"

        memory = tc.get(f"/api/v1/businesses/{biz['id']}/memory", headers=owner_headers).json()
        assert {"growth_proposal", "portfolio_decision"} <= {m["category"] for m in memory}
    app.state.engine.dispose()


def test_growth_without_proposals_creates_no_work(migrated_db, tmp_path, owner_headers):
    from app.agents.models import TurnResult
    from app.agents.orchestrator import run_orchestrator_tick
    from app.auth.owner import Owner

    class Silent:
        provider = "mock"

        def run_turn(self, request):
            return TurnResult(provider="mock", model=request.model, input_tokens=0, output_tokens=0,
                              estimated_cost_usd=Decimal("0"), output_text="Nothing to propose.")

    settings = _settings(migrated_db, tmp_path / "d")
    app = create_app(settings)
    with TestClient(app) as tc:
        _clear_stop(tc, owner_headers)
        biz = _business(tc, owner_headers, "growth-b")
        tc.post(
            f"/api/v1/businesses/{biz['id']}/tasks",
            headers=owner_headers,
            json={"title": "Growth review", "task_type": "growth"},
        )
    session = app.state.session_factory()
    try:
        res = run_orchestrator_tick(
            session, settings, owner=Owner(user_id=str(OWNER_ID)), model_client=Silent()
        )
        assert res.agent_role == "growth" and res.created_task_ids == []
        tasks = session.execute(select(Task).where(Task.business_id == UUID(biz["id"]))).scalars().all()
        assert len(tasks) == 1
    finally:
        session.close()
    app.state.engine.dispose()


def test_product_agent_picks_pdf_generator_for_guides(migrated_db, tmp_path, owner_headers):
    app = create_app(_settings(migrated_db, tmp_path / "d"))
    with TestClient(app) as tc:
        _clear_stop(tc, owner_headers)
        biz = _business(tc, owner_headers, "prod-pdf")
        task = tc.post(
            f"/api/v1/businesses/{biz['id']}/tasks",
            headers=owner_headers,
            json={"title": "Build product: Beginner sourdough guide", "task_type": "product"},
        ).json()
        resp = tc.post(
            f"/api/v1/businesses/{biz['id']}/tasks/{task['id']}/run",
            headers=owner_headers,
            json={"agent_role": "product"},
        )
        assert resp.status_code == 201, resp.text
        delivs = tc.get(f"/api/v1/businesses/{biz['id']}/deliverables", headers=owner_headers).json()
        assert delivs and {d["generator_key"] for d in delivs} == {"pdf_document"}
        assert all(d["validation_status"] == "passed" for d in delivs)
    app.state.engine.dispose()


# --- 5. Schema -----------------------------------------------------------------


def test_new_roles_and_memory_categories_are_allowed_by_db(app):
    insp = inspect(app.state.engine)
    assert "business_memory" in insp.get_table_names()
    session = app.state.session_factory()
    try:
        from app.db.models import AGENT_ROLES, MEMORY_CATEGORIES

        assert {"finance", "growth"} <= set(AGENT_ROLES)
        assert {"finance_report", "growth_proposal"} <= set(MEMORY_CATEGORIES)
    finally:
        session.close()
