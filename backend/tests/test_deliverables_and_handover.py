"""Tests for Milestone 7: extensible deliverables registry, Excel Job Manager
generator (blank + worked example), automated QA validator, agent-driven
deliverable generation, automated Research -> Product handover, approval sync,
download endpoint, and cross-business isolation.
"""

from io import BytesIO
from pathlib import Path
from uuid import UUID

from fastapi.testclient import TestClient
import openpyxl
import pytest

from app.config import Settings
from app.deliverables.qa import validate_excel_job_manager_bytes
from app.deliverables.registry import (
    DeliverableGeneratorRegistry,
    GeneratedFile,
    get_default_registry,
)
from app.main import create_app
from tests.conftest import JWT_SECRET, OWNER_ID


def _make_settings(db_url: str, storage_dir: Path, **overrides) -> Settings:
    defaults = dict(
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
    defaults.update(overrides)
    return Settings(**defaults)


# --- 1. Extensible registry (not hardcoded to one product) ------------------


def test_registry_is_extensible_to_future_business_types():
    class MarkdownSpecGenerator:
        key = "micro_saas_spec"
        label = "Micro-SaaS Spec (Markdown)"
        description = "Generates a product spec document for a micro-SaaS."

        def generate(self, context):
            content = f"# {context.get('title', 'Spec')}\n".encode("utf-8")
            return [
                GeneratedFile(
                    variant="standard",
                    title="Micro-SaaS Spec",
                    file_name="spec.md",
                    mime_type="text/markdown",
                    content_bytes=content,
                )
            ]

        def validate(self, generated):
            return {"passed": len(generated.content_bytes) > 0, "checks": []}

    reg = get_default_registry()
    reg.register(MarkdownSpecGenerator())
    keys = {g["key"] for g in reg.list_generators()}
    assert "excel_job_manager" in keys
    assert "micro_saas_spec" in keys


# --- 2. Excel Job Manager generator & automated QA --------------------------


def test_excel_job_manager_generates_valid_blank_and_worked_example():
    gen = get_default_registry().get("excel_job_manager")
    files = gen.generate(
        {"title": "Small Business Job Manager", "currency": "GBP", "recommended_price": "24.00"}
    )
    assert len(files) == 2
    by_variant = {f.variant: f for f in files}
    assert set(by_variant.keys()) == {"blank", "worked_example"}

    for variant, gf in by_variant.items():
        report = gen.validate(gf)
        assert report["passed"] is True, f"QA failed for {variant}: {report}"
        assert report["formula_count"] >= 40
        assert len(report["manual_checks_required"]) >= 2

        wb = openpyxl.load_workbook(BytesIO(gf.content_bytes), data_only=False)
        assert "Start Here & Settings" in wb.sheetnames
        assert "Dashboard" in wb.sheetnames
        assert len(wb["Quotes"].data_validations.dataValidation) >= 2
        total_cf_rules = sum(
            len(cf.rules) for cf in wb["Invoices & Payments"].conditional_formatting
        )
        assert total_cf_rules >= 3


def test_qa_validator_flags_corrupt_or_error_workbooks():
    corrupt_report = validate_excel_job_manager_bytes(b"not-an-xlsx", variant="blank")
    assert corrupt_report["passed"] is False

    # Inject a #REF! error token into a real workbook and confirm QA catches it
    gen = get_default_registry().get("excel_job_manager")
    blank = gen.generate({"title": "Test", "currency": "GBP"})[0]
    wb = openpyxl.load_workbook(BytesIO(blank.content_bytes))
    wb["Dashboard"]["H1"] = "=#REF!"
    buf = BytesIO()
    wb.save(buf)
    broken_report = validate_excel_job_manager_bytes(buf.getvalue(), variant="blank")
    assert broken_report["passed"] is False
    failed_names = [c["name"] for c in broken_report["checks"] if not c["passed"]]
    assert "zero_excel_error_tokens" in failed_names


# --- 3. Full automated workflow: Research -> Product -> Deliverables -> QA -> Approval Inbox ---


def test_automated_research_to_product_handover_generates_deliverables_and_approval(
    migrated_db, tmp_path, owner_headers
):
    settings = _make_settings(migrated_db, tmp_path / "deliverables")
    app = create_app(settings)

    with TestClient(app) as tc:
        # Clear emergency stop explicitly
        tc.post(
            "/api/v1/system/emergency-stop/clear",
            headers=owner_headers,
            json={"reason": "Owner cleared stop for Milestone 7 end-to-end test"},
        )

        # Create Business A and Business B (for isolation checks)
        biz_a = tc.post(
            "/api/v1/businesses",
            headers=owner_headers,
            json={
                "name": "Digital Templates for Sole Traders",
                "slug": "sole-trader-m7",
                "status": "active",
                "currency": "GBP",
            },
        ).json()
        biz_b = tc.post(
            "/api/v1/businesses",
            headers=owner_headers,
            json={
                "name": "Other Business",
                "slug": "other-biz-m7",
                "status": "active",
                "currency": "USD",
            },
        ).json()

        # Product can be created WITHOUT a price (left for Research Agent)
        prod = tc.post(
            f"/api/v1/businesses/{biz_a['id']}/products",
            headers=owner_headers,
            json={"name": "Small Business Job Manager Excel Workbook", "currency": "GBP"},
        )
        assert prod.status_code == 201
        assert prod.json()["unit_price"] is None

        # Queue Research task and run with auto_handover=True
        research_task = tc.post(
            f"/api/v1/businesses/{biz_a['id']}/tasks",
            headers=owner_headers,
            json={
                "title": "Research fair market price for Small Business Job Manager Excel workbook",
                "task_type": "research",
            },
        ).json()

        run_resp = tc.post(
            f"/api/v1/businesses/{biz_a['id']}/tasks/{research_task['id']}/run",
            headers=owner_headers,
            json={"agent_role": "research", "auto_handover": True},
        )
        assert run_resp.status_code == 201
        final_run = run_resp.json()
        # Final run returned is the Product Agent run halting in awaiting_approval!
        assert final_run["agent_role"] == "product"
        assert final_run["status"] == "awaiting_approval"

        # Deliverables were automatically generated, versioned (v1), and QA-passed
        delivs = tc.get(
            f"/api/v1/businesses/{biz_a['id']}/deliverables", headers=owner_headers
        ).json()
        assert len(delivs) == 2
        assert {d["variant"] for d in delivs} == {"blank", "worked_example"}
        assert all(d["version"] == 1 for d in delivs)
        assert all(d["validation_status"] == "passed" for d in delivs)
        assert all(d["approval_status"] == "pending_approval" for d in delivs)
        assert all(d["approval_id"] is not None for d in delivs)

        # Business B cannot see or download Business A's deliverables
        assert (
            tc.get(f"/api/v1/businesses/{biz_b['id']}/deliverables", headers=owner_headers).json()
            == []
        )
        cross_dl = tc.get(
            f"/api/v1/businesses/{biz_b['id']}/deliverables/{delivs[0]['id']}/download",
            headers=owner_headers,
        )
        assert cross_dl.status_code == 404

        # Download actual .xlsx bytes and verify it opens cleanly as an Excel workbook
        dl = tc.get(
            f"/api/v1/businesses/{biz_a['id']}/deliverables/{delivs[0]['id']}/download",
            headers=owner_headers,
        )
        assert dl.status_code == 200
        wb = openpyxl.load_workbook(BytesIO(dl.content))
        assert "Dashboard" in wb.sheetnames

        # Approve in Approval Inbox -> deliverables sync to approval_status == "approved"
        approval_id = delivs[0]["approval_id"]
        appr_resp = tc.post(
            f"/api/v1/approvals/{approval_id}/approve",
            headers=owner_headers,
            json={"reason": "Owner inspected Excel workbooks and approved"},
        )
        assert appr_resp.status_code == 200

        delivs_after = tc.get(
            f"/api/v1/businesses/{biz_a['id']}/deliverables", headers=owner_headers
        ).json()
        assert all(d["approval_status"] == "approved" for d in delivs_after)

        # Manual one-click handover also works and increments version to v2!
        ho_resp = tc.post(
            f"/api/v1/businesses/{biz_a['id']}/tasks/{research_task['id']}/handover-to-product",
            headers=owner_headers,
        )
        assert ho_resp.status_code == 201
        delivs_v2 = tc.get(
            f"/api/v1/businesses/{biz_a['id']}/deliverables", headers=owner_headers
        ).json()
        assert len(delivs_v2) == 4
        assert max(d["version"] for d in delivs_v2) == 2
