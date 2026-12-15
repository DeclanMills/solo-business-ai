"""PostgreSQL Row-Level Security (RLS) tests using a non-superuser role.

These tests run ONLY against an isolated local PostgreSQL test database
(verified by ``is_safe_test_database_url``) and execute queries as a
dedicated ``NOSUPERUSER NOBYPASSRLS`` role so PostgreSQL genuinely enforces
every RLS policy.
"""

from datetime import datetime, timezone
from decimal import Decimal
import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError

from app.auth.owner import Owner
from app.db.models import (
    AIUsageCost,
    AgentRun,
    Approval,
    BusinessMemory,
    Deliverable,
    FinancialEntry,
    Product,
    Task,
)
from app.db.safety import is_safe_test_database_url
from app.db.scope import business_scope, owner_portfolio_scope
from app.services import businesses as business_service
from tests.conftest import OWNER_ID

RLS_ROLE = "solo_app_rls_test"

BUSINESS_TABLES = (
    "products",
    "tasks",
    "approvals",
    "financial_entries",
    "ai_usage_costs",
    "agent_runs",
    "deliverables",
    "business_memory",
)


@pytest.fixture
def pg_rls_setup(app, db_session):
    url = app.state.settings.database_url
    if make_url(url).get_backend_name() != "postgresql":
        pytest.skip("PostgreSQL Row-Level Security tests require PostgreSQL")
    assert is_safe_test_database_url(url)

    # Create a dedicated non-superuser, non-bypassrls role for RLS verification
    db_session.execute(
        text(
            f"""
            DO $$
            BEGIN
                IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{RLS_ROLE}') THEN
                    CREATE ROLE {RLS_ROLE} NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS;
                ELSE
                    ALTER ROLE {RLS_ROLE} NOSUPERUSER NOBYPASSRLS;
                END IF;
            END
            $$;
            """
        )
    )
    db_session.execute(text(f"GRANT USAGE ON SCHEMA public TO {RLS_ROLE}"))
    db_session.execute(
        text(
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON "
            f"businesses, products, tasks, approvals, financial_entries, ai_usage_costs, agent_runs, deliverables, business_memory "
            f"TO {RLS_ROLE}"
        )
    )
    db_session.execute(text(f"GRANT SELECT, INSERT ON audit_logs TO {RLS_ROLE}"))
    db_session.execute(text(f"GRANT SELECT ON system_state TO {RLS_ROLE}"))
    db_session.commit()

    # Confirm the role truly cannot bypass RLS
    rolsuper, rolbypassrls = db_session.execute(
        text("SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = :r"),
        {"r": RLS_ROLE},
    ).one()
    assert rolsuper is False
    assert rolbypassrls is False

    # Seed two businesses and rows in every business-scoped table
    owner = Owner(user_id=str(OWNER_ID))
    biz_a = business_service.create_business(db_session, owner=owner, name="Biz A", slug="rls-a")
    biz_b = business_service.create_business(db_session, owner=owner, name="Biz B", slug="rls-b")
    now = datetime.now(timezone.utc)

    for biz in (biz_a, biz_b):
        with business_scope(db_session, biz.id):
            prod = Product(business_id=biz.id, name=f"Prod {biz.slug}", currency="GBP")
            db_session.add(prod)
            db_session.flush()
            task = Task(
                business_id=biz.id,
                product_id=prod.id,
                title=f"Task {biz.slug}",
                task_type="research",
            )
            db_session.add(task)
            db_session.flush()
            db_session.add_all(
                [
                    Approval(
                        business_id=biz.id,
                        task_id=task.id,
                        action_type="publish",
                        summary=f"Appr {biz.slug}",
                        payload={},
                        requested_by="agent:rls",
                    ),
                    FinancialEntry(
                        business_id=biz.id,
                        product_id=prod.id,
                        entry_type="revenue",
                        amount=Decimal("42.00"),
                        currency="GBP",
                        category="sales",
                        occurred_at=now,
                    ),
                    AIUsageCost(
                        business_id=biz.id,
                        task_id=task.id,
                        provider="openai",
                        model="m",
                        input_tokens=10,
                        output_tokens=10,
                        estimated_cost_usd=Decimal("0.002000"),
                    ),
                    AgentRun(
                        business_id=biz.id,
                        task_id=task.id,
                        agent_role="research",
                        provider="stub",
                        model="test-model",
                        status="completed",
                        turns_used=1,
                        total_input_tokens=10,
                        total_output_tokens=10,
                        total_estimated_cost_usd=Decimal("0.002000"),
                    ),
                    Deliverable(
                        business_id=biz.id,
                        originating_task_id=task.id,
                        generator_key="excel_job_manager",
                        variant="blank",
                        version=1,
                        title=f"Workbook {biz.slug}",
                        file_name="v1_test.xlsx",
                        mime_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        file_size_bytes=1024,
                        storage_path=f"{biz.id}/v1_test.xlsx",
                        sha256_hex="0" * 64,
                        validation_status="passed",
                        validation_report={"passed": True, "checks": []},
                        approval_status="draft",
                        metadata_json={},
                    ),
                    BusinessMemory(
                        business_id=biz.id,
                        source_task_id=task.id,
                        source_agent_role="research",
                        category="research_finding",
                        title=f"Memory {biz.slug}",
                        content="finding",
                        created_at=now,
                    ),
                ]
            )
            db_session.commit()

    return owner, biz_a, biz_b


def test_rls_fails_closed_when_no_scope_is_set(db_session, pg_rls_setup):
    _owner, biz_a, _biz_b = pg_rls_setup
    db_session.execute(text(f"SET LOCAL ROLE {RLS_ROLE}"))

    for table in ("businesses", *BUSINESS_TABLES, "audit_logs"):
        count = db_session.execute(text(f"SELECT count(*) FROM {table}")).scalar_one()
        assert count == 0, f"Expected 0 rows from {table} without scope, got {count}"

    # Raw INSERT without scope must also be rejected
    with pytest.raises(DBAPIError):
        db_session.execute(
            text(
                "INSERT INTO products (id, business_id, name, status, currency) "
                "VALUES (:id, :bid, 'Unscoped', 'idea', 'GBP')"
            ),
            {"id": uuid.uuid4(), "bid": biz_a.id},
        )
    db_session.rollback()


def test_rls_fails_closed_for_invalid_scope_values(db_session, pg_rls_setup):
    db_session.execute(text(f"SET LOCAL ROLE {RLS_ROLE}"))
    db_session.execute(
        text(
            "SELECT set_config('app.scope_mode', 'business', true), "
            "set_config('app.current_business_id', 'not-a-uuid', true)"
        )
    )
    assert db_session.execute(text("SELECT count(*) FROM products")).scalar_one() == 0

    db_session.execute(text("SELECT set_config('app.scope_mode', 'unknown_mode', true)"))
    assert db_session.execute(text("SELECT count(*) FROM businesses")).scalar_one() == 0
    db_session.rollback()


def test_rls_strictly_isolates_single_business_reads_and_writes(db_session, pg_rls_setup):
    _owner, biz_a, biz_b = pg_rls_setup
    db_session.execute(text(f"SET LOCAL ROLE {RLS_ROLE}"))

    with business_scope(db_session, biz_a.id):
        # Businesses table only shows Business A
        biz_ids = db_session.execute(text("SELECT id FROM businesses")).scalars().all()
        assert biz_ids == [biz_a.id]

        # Every business-scoped table only shows Business A's rows
        for table in BUSINESS_TABLES:
            rows = db_session.execute(text(f"SELECT business_id FROM {table}")).scalars().all()
            assert rows == [biz_a.id], f"RLS leak in {table}: {rows}"

        # Audit logs only show Business A's rows (not Business B, not global NULL rows)
        audit_biz_ids = db_session.execute(
            text("SELECT business_id FROM audit_logs")
        ).scalars().all()
        assert len(audit_biz_ids) >= 1
        assert all(bid == biz_a.id for bid in audit_biz_ids)

        # Updating Business B's product under Business A scope affects 0 rows
        res = db_session.execute(
            text("UPDATE products SET name = 'Hacked' WHERE business_id = :bid"),
            {"bid": biz_b.id},
        )
        assert res.rowcount == 0

        # Inserting into Business B under Business A scope is rejected by RLS WITH CHECK
        with pytest.raises(DBAPIError):
            with db_session.begin_nested():
                db_session.execute(
                    text(
                        "INSERT INTO products (id, business_id, name, status, currency) "
                        "VALUES (:id, :bid, 'Cross-insert', 'idea', 'GBP')"
                    ),
                    {"id": uuid.uuid4(), "bid": biz_b.id},
                )

        # Business scope cannot create new businesses (owner_all only)
        with pytest.raises(DBAPIError):
            with db_session.begin_nested():
                db_session.execute(
                    text(
                        "INSERT INTO businesses (id, name, slug, status, currency) "
                        "VALUES (:id, 'Rogue', 'rogue-biz', 'draft', 'GBP')"
                    ),
                    {"id": uuid.uuid4()},
                )

    # Exiting business_scope resets settings -> fails closed again in same transaction
    assert db_session.execute(text("SELECT count(*) FROM products")).scalar_one() == 0
    db_session.rollback()


def test_rls_owner_portfolio_scope_sees_all_businesses_under_non_superuser_role(
    app, db_session, pg_rls_setup
):
    owner, biz_a, biz_b = pg_rls_setup
    db_session.execute(text(f"SET LOCAL ROLE {RLS_ROLE}"))

    with owner_portfolio_scope(db_session, owner=owner):
        biz_ids = set(db_session.execute(text("SELECT id FROM businesses")).scalars().all())
        assert biz_ids == {biz_a.id, biz_b.id}

        for table in BUSINESS_TABLES:
            seen = set(db_session.execute(text(f"SELECT business_id FROM {table}")).scalars().all())
            assert seen == {biz_a.id, biz_b.id}

        # Owner scope also sees global (business_id IS NULL) + all business audit logs
        audit_biz_ids = set(
            db_session.execute(text("SELECT business_id FROM audit_logs")).scalars().all()
        )
        assert None in audit_biz_ids
        assert biz_a.id in audit_biz_ids
        assert biz_b.id in audit_biz_ids

        # Portfolio overview service runs cleanly under the non-superuser role
        overview = business_service.get_portfolio_overview(
            db_session, owner=owner, settings=app.state.settings
        )
        assert overview.total_businesses == 2
        assert overview.portfolio_actual_financials.revenue_by_currency == {"GBP": Decimal("84.00")}
        assert overview.portfolio_estimated_ai_usage_cost_usd == Decimal("0.004000")

        # Audit logs remain append-only even in owner scope
        with pytest.raises(DBAPIError):
            with db_session.begin_nested():
                db_session.execute(text("DELETE FROM audit_logs"))

        # Businesses cannot be deleted even in owner scope (RLS has no DELETE policy -> 0 rows)
        del_res = db_session.execute(text("DELETE FROM businesses"))
        assert del_res.rowcount == 0
        assert db_session.execute(text("SELECT count(*) FROM businesses")).scalar_one() == 2

    # After leaving owner_portfolio_scope, access fails closed again
    assert db_session.execute(text("SELECT count(*) FROM businesses")).scalar_one() == 0
    db_session.rollback()


# Tables in the public schema that intentionally do NOT carry Row-Level
# Security. Every addition here must be justified: these tables are not
# business- or owner-scoped data.
#   - alembic_version: migration bookkeeping owned by Alembic.
#   - system_state: global singleton (e.g. kill switch), read-only for the app role.
RLS_EXEMPT_TABLES = frozenset({"alembic_version", "system_state"})


def test_every_public_table_enforces_row_level_security(app, db_session):
    """Fail if any table in ``public`` lacks ENABLE + FORCE RLS and a policy.

    Introspects the migrated schema instead of a hardcoded list, so a new
    table added by a future migration is covered automatically.
    """
    url = app.state.settings.database_url
    if make_url(url).get_backend_name() != "postgresql":
        pytest.skip("PostgreSQL Row-Level Security tests require PostgreSQL")
    assert is_safe_test_database_url(url)

    rows = db_session.execute(
        text(
            """
            SELECT c.relname,
                   c.relrowsecurity,
                   c.relforcerowsecurity,
                   (SELECT count(*) FROM pg_policy p WHERE p.polrelid = c.oid) AS policy_count
            FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = 'public'
              AND c.relkind IN ('r', 'p')
            ORDER BY c.relname
            """
        )
    ).all()
    db_session.rollback()

    table_names = {row.relname for row in rows}
    # Sanity check: introspection must actually see the migrated schema.
    assert {"businesses", *BUSINESS_TABLES, "audit_logs"} <= table_names

    stale_exemptions = RLS_EXEMPT_TABLES - table_names - {"alembic_version"}
    assert not stale_exemptions, f"RLS allowlist names missing tables: {sorted(stale_exemptions)}"

    problems = []
    for row in rows:
        if row.relname in RLS_EXEMPT_TABLES:
            continue
        missing = []
        if not row.relrowsecurity:
            missing.append("ENABLE ROW LEVEL SECURITY")
        if not row.relforcerowsecurity:
            missing.append("FORCE ROW LEVEL SECURITY")
        if row.policy_count < 1:
            missing.append("at least one RLS policy")
        if missing:
            problems.append(f"{row.relname}: missing {', '.join(missing)}")

    assert not problems, (
        "Tables in the public schema without full Row-Level Security "
        "(fix the migration, or add a justified entry to RLS_EXEMPT_TABLES):\n  "
        + "\n  ".join(problems)
    )
