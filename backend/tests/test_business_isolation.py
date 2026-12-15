"""Application-layer business isolation tests (run on both SQLite and PostgreSQL)."""

from datetime import datetime, timezone
from decimal import Decimal

import pytest

from app.auth.owner import Owner
from app.db.models import (
    AIUsageCost,
    Approval,
    AuditLog,
    FinancialEntry,
    Product,
    Task,
)
from app.db.scope import CrossBusinessAccessError, business_scope, owner_portfolio_scope
from app.services import businesses as business_service


def test_business_scope_isolates_reads_and_blocks_cross_business_writes(db_session):
    owner = Owner(user_id="11111111-1111-4111-8111-111111111111")
    biz_a = business_service.create_business(db_session, owner=owner, name="A", slug="iso-a")
    biz_b = business_service.create_business(db_session, owner=owner, name="B", slug="iso-b")
    now = datetime.now(timezone.utc)

    with business_scope(db_session, biz_a.id) as scoped_a:
        prod_a = scoped_a.add(Product(name="Prod A", currency="GBP"))
        task_a = scoped_a.add(Task(title="Task A", task_type="research"))
        appr_a = scoped_a.add(
            Approval(action_type="publish", summary="A", payload={}, requested_by="agent:a")
        )
        fin_a = scoped_a.add(
            FinancialEntry(
                entry_type="revenue",
                amount=Decimal("50.00"),
                currency="GBP",
                category="sales",
                occurred_at=now,
            )
        )
        ai_a = scoped_a.add(
            AIUsageCost(
                provider="openai",
                model="m",
                input_tokens=10,
                output_tokens=10,
                estimated_cost_usd=Decimal("0.001000"),
            )
        )
        db_session.commit()

    with business_scope(db_session, biz_b.id) as scoped_b:
        prod_b = scoped_b.add(Product(name="Prod B", currency="USD"))
        db_session.commit()

    # Inside Business A scope, only Business A records are visible
    with business_scope(db_session, biz_a.id) as scoped_a:
        assert [p.id for p in db_session.execute(scoped_a.select(Product)).scalars().all()] == [
            prod_a.id
        ]
        assert scoped_a.get(Product, prod_a.id) is not None
        assert scoped_a.get(Product, prod_b.id) is None
        assert scoped_a.get(Task, task_a.id) is not None
        assert scoped_a.get(Approval, appr_a.id) is not None
        assert scoped_a.get(FinancialEntry, fin_a.id) is not None
        assert scoped_a.get(AIUsageCost, ai_a.id) is not None
        audit_ids = [
            row.business_id
            for row in db_session.execute(scoped_a.select(AuditLog)).scalars().all()
        ]
        assert audit_ids == [biz_a.id]

        # Writing a Business B object inside Business A scope is rejected immediately
        with pytest.raises(CrossBusinessAccessError):
            scoped_a.add(Product(business_id=biz_b.id, name="Sneaky", currency="USD"))


def test_owner_portfolio_scope_requires_authenticated_owner(db_session):
    with pytest.raises(TypeError):
        with owner_portfolio_scope(db_session, owner=None):  # type: ignore[arg-type]
            pass
    with pytest.raises(TypeError):
        with owner_portfolio_scope(db_session, owner="not-an-owner"):  # type: ignore[arg-type]
            pass
