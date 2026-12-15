"""Milestone 2 schema tests: migrations, fixed-precision decimals, separation, and FKs."""

from datetime import datetime, timezone
from decimal import Decimal
import uuid

import pytest
from sqlalchemy import inspect, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError, IntegrityError, StatementError

from app.auth.owner import Owner
from app.db.migrate import downgrade_database, upgrade_database
from app.db.models import (
    AIUsageCost,
    Approval,
    AuditLog,
    Business,
    FinancialEntry,
    Product,
    Task,
)
from app.services import businesses as business_service


def _make_business(db, slug: str) -> Business:
    return business_service.create_business(
        db,
        owner=Owner(user_id="11111111-1111-4111-8111-111111111111"),
        name=f"Business {slug}",
        slug=slug,
        currency="GBP",
    )


def test_migration_upgrade_downgrade_roundtrip(settings, migrated_db):
    downgrade_database(migrated_db, "0001_foundation")
    downgrade_database(migrated_db, "base")
    upgrade_database(migrated_db, "head")


def test_no_floating_point_columns_exist_in_schema(app):
    inspector = inspect(app.state.engine)
    forbidden = ("FLOAT", "REAL", "DOUBLE")
    for table_name in inspector.get_table_names():
        for col in inspector.get_columns(table_name):
            col_type = str(col["type"]).upper()
            for bad in forbidden:
                assert bad not in col_type, f"{table_name}.{col['name']} uses float type {col_type}"


def test_financial_columns_use_fixed_precision_storage(app, db_session):
    biz = _make_business(db_session, "decimal-check")
    entry = FinancialEntry(
        business_id=biz.id,
        entry_type="revenue",
        amount=Decimal("0.10"),
        currency="GBP",
        category="sales",
        occurred_at=datetime.now(timezone.utc),
    )
    entry2 = FinancialEntry(
        business_id=biz.id,
        entry_type="revenue",
        amount=Decimal("0.20"),
        currency="GBP",
        category="sales",
        occurred_at=datetime.now(timezone.utc),
    )
    ai_cost = AIUsageCost(
        business_id=biz.id,
        provider="openai",
        model="configured-model",
        input_tokens=100,
        output_tokens=50,
        estimated_cost_usd=Decimal("0.001250"),
    )
    db_session.add_all([entry, entry2, ai_cost])
    db_session.commit()

    rows = db_session.execute(
        select(FinancialEntry.amount).where(FinancialEntry.business_id == biz.id)
    ).scalars().all()
    assert sum(rows, Decimal("0.00")) == Decimal("0.30")
    assert all(isinstance(r, Decimal) for r in rows)

    cost_val = db_session.execute(
        select(AIUsageCost.estimated_cost_usd).where(AIUsageCost.business_id == biz.id)
    ).scalar_one()
    assert isinstance(cost_val, Decimal)
    assert cost_val == Decimal("0.001250")

    backend = make_url(app.state.settings.database_url).get_backend_name()
    if backend == "postgresql":
        pg_type = db_session.execute(
            text("SELECT pg_typeof(amount)::text FROM financial_entries LIMIT 1")
        ).scalar_one()
        assert pg_type == "numeric"
        prec, scale = db_session.execute(
            text(
                "SELECT numeric_precision, numeric_scale FROM information_schema.columns "
                "WHERE table_name = 'financial_entries' AND column_name = 'amount'"
            )
        ).one()
        assert (prec, scale) == (14, 2)
        ai_prec, ai_scale = db_session.execute(
            text(
                "SELECT numeric_precision, numeric_scale FROM information_schema.columns "
                "WHERE table_name = 'ai_usage_costs' AND column_name = 'estimated_cost_usd'"
            )
        ).one()
        assert (ai_prec, ai_scale) == (12, 6)
    else:
        # On SQLite, FixedDecimal stores exact quantized text — never IEEE-754 real.
        sqlite_type = db_session.execute(
            text("SELECT typeof(amount) FROM financial_entries LIMIT 1")
        ).scalar_one()
        assert sqlite_type == "text"
        ai_sqlite_type = db_session.execute(
            text("SELECT typeof(estimated_cost_usd) FROM ai_usage_costs LIMIT 1")
        ).scalar_one()
        assert ai_sqlite_type == "text"


def test_float_values_rejected_for_money_and_ai_cost(db_session):
    biz = _make_business(db_session, "no-floats")
    with pytest.raises((TypeError, StatementError)):
        db_session.add(
            FinancialEntry(
                business_id=biz.id,
                entry_type="revenue",
                amount=19.99,  # type: ignore[arg-type]
                currency="GBP",
                category="sales",
                occurred_at=datetime.now(timezone.utc),
            )
        )
        db_session.commit()
    db_session.rollback()

    with pytest.raises((TypeError, StatementError)):
        db_session.add(
            AIUsageCost(
                business_id=biz.id,
                provider="openai",
                model="m",
                input_tokens=1,
                output_tokens=1,
                estimated_cost_usd=0.001,  # type: ignore[arg-type]
            )
        )
        db_session.commit()
    db_session.rollback()


def test_excess_decimal_scale_rejected(db_session):
    biz = _make_business(db_session, "scale-check")
    with pytest.raises((ValueError, StatementError)):
        db_session.add(
            FinancialEntry(
                business_id=biz.id,
                entry_type="expense",
                amount=Decimal("10.123"),
                currency="GBP",
                category="hosting",
                occurred_at=datetime.now(timezone.utc),
            )
        )
        db_session.commit()
    db_session.rollback()


@pytest.mark.parametrize("bad_amount", [Decimal("0.00"), Decimal("-1.00")])
def test_financial_entries_require_positive_amount(db_session, bad_amount):
    biz = _make_business(db_session, f"pos-{abs(int(bad_amount))}")
    with pytest.raises(IntegrityError):
        db_session.add(
            FinancialEntry(
                business_id=biz.id,
                entry_type="revenue",
                amount=bad_amount,
                currency="GBP",
                category="sales",
                occurred_at=datetime.now(timezone.utc),
            )
        )
        db_session.commit()
    db_session.rollback()


def test_ai_usage_costs_reject_negative_cost_and_tokens(db_session):
    biz = _make_business(db_session, "ai-cost-check")
    with pytest.raises(IntegrityError):
        db_session.add(
            AIUsageCost(
                business_id=biz.id,
                provider="openai",
                model="m",
                input_tokens=10,
                output_tokens=5,
                estimated_cost_usd=Decimal("-0.000001"),
            )
        )
        db_session.commit()
    db_session.rollback()

    with pytest.raises(IntegrityError):
        db_session.add(
            AIUsageCost(
                business_id=biz.id,
                provider="openai",
                model="m",
                input_tokens=-1,
                output_tokens=0,
                estimated_cost_usd=Decimal("0.000000"),
            )
        )
        db_session.commit()
    db_session.rollback()


def test_cross_business_foreign_keys_rejected_at_db_level(db_session):
    biz_a = _make_business(db_session, "biz-a")
    biz_b = _make_business(db_session, "biz-b")

    prod_a = Product(business_id=biz_a.id, name="Product A", currency="GBP")
    db_session.add(prod_a)
    db_session.commit()

    task_a = Task(
        business_id=biz_a.id,
        product_id=prod_a.id,
        title="Task A",
        task_type="research",
    )
    db_session.add(task_a)
    db_session.commit()

    # Task in Business B cannot reference Product in Business A
    with pytest.raises(IntegrityError):
        db_session.add(
            Task(
                business_id=biz_b.id,
                product_id=prod_a.id,
                title="Cross-business task",
                task_type="research",
            )
        )
        db_session.commit()
    db_session.rollback()

    # Approval in Business B cannot reference Task in Business A
    with pytest.raises(IntegrityError):
        db_session.add(
            Approval(
                business_id=biz_b.id,
                task_id=task_a.id,
                action_type="publish",
                summary="Cross-business approval",
                payload={},
                requested_by="agent:test",
            )
        )
        db_session.commit()
    db_session.rollback()

    # FinancialEntry in Business B cannot reference Product in Business A
    with pytest.raises(IntegrityError):
        db_session.add(
            FinancialEntry(
                business_id=biz_b.id,
                product_id=prod_a.id,
                entry_type="revenue",
                amount=Decimal("25.00"),
                currency="GBP",
                category="sales",
                occurred_at=datetime.now(timezone.utc),
            )
        )
        db_session.commit()
    db_session.rollback()

    # AIUsageCost in Business B cannot reference Task in Business A
    with pytest.raises(IntegrityError):
        db_session.add(
            AIUsageCost(
                business_id=biz_b.id,
                task_id=task_a.id,
                provider="openai",
                model="m",
                input_tokens=10,
                output_tokens=10,
                estimated_cost_usd=Decimal("0.000500"),
            )
        )
        db_session.commit()
    db_session.rollback()


def test_audit_log_rejects_unknown_business_id(db_session):
    with pytest.raises(DBAPIError):
        db_session.add(
            AuditLog(
                business_id=uuid.uuid4(),
                actor_type="system",
                event_type="orphan.event",
                details={},
            )
        )
        db_session.commit()
    db_session.rollback()


def test_businesses_cannot_be_deleted_and_archiving_preserves_audit_logs(db_session):
    owner = Owner(user_id="11111111-1111-4111-8111-111111111111")
    biz = business_service.create_business(
        db_session, owner=owner, name="Preserve Me", slug="preserve-me"
    )
    business_service.update_business(
        db_session, owner=owner, business_id=biz.id, changes={"status": "archived"}
    )

    # Hard delete is blocked at the database level
    with pytest.raises(DBAPIError):
        db_session.execute(text("DELETE FROM businesses WHERE id = :id"), {"id": biz.id})
        db_session.commit()
    db_session.rollback()

    # All audit logs for the archived business remain intact and append-only
    logs = (
        db_session.execute(
            select(AuditLog)
            .where(AuditLog.business_id == biz.id)
            .order_by(AuditLog.created_at.asc())
        )
        .scalars()
        .all()
    )
    assert [log.event_type for log in logs] == ["business.created", "business.archived"]

    with pytest.raises(DBAPIError):
        db_session.execute(
            text("DELETE FROM audit_logs WHERE business_id = :id"), {"id": biz.id}
        )
        db_session.commit()
    db_session.rollback()
