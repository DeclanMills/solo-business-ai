"""Milestone 3: approval governance execution tracking and idempotency.

Adds execution state and idempotency columns to ``approvals``:
  * ``idempotency_key``  - optional caller-provided key (unique per business)
  * ``execution_status`` - ``not_executed`` | ``executed`` | ``blocked`` | ``failed``
  * ``executed_at``      - timestamp when execution succeeded
  * ``execution_result`` - structured JSON/JSONB result recorded once

Revision ID: 0003_approval_governance
Revises: 0002_business_schema
Create Date: 2026-12-15
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0003_approval_governance"
down_revision = "0002_business_schema"
branch_labels = None
depends_on = None


def upgrade() -> None:
    json_type = sa.JSON().with_variant(JSONB(), "postgresql")

    op.add_column(
        "approvals",
        sa.Column("idempotency_key", sa.String(128), nullable=True),
    )
    op.add_column(
        "approvals",
        sa.Column(
            "execution_status",
            sa.String(32),
            nullable=False,
            server_default="not_executed",
        ),
    )
    op.add_column(
        "approvals",
        sa.Column("executed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "approvals",
        sa.Column("execution_result", json_type, nullable=True),
    )

    dialect = op.get_bind().dialect.name
    if dialect == "postgresql":
        op.create_check_constraint(
            "ck_approvals_execution_status",
            "approvals",
            "execution_status IN ('not_executed', 'executed', 'blocked', 'failed')",
        )
    op.create_index(
        "uq_approvals_business_idempotency_key",
        "approvals",
        ["business_id", "idempotency_key"],
        unique=True,
        sqlite_where=sa.text("idempotency_key IS NOT NULL"),
        postgresql_where=sa.text("idempotency_key IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("uq_approvals_business_idempotency_key", table_name="approvals")
    dialect = op.get_bind().dialect.name
    if dialect == "postgresql":
        op.drop_constraint("ck_approvals_execution_status", "approvals", type_="check")
    op.drop_column("approvals", "execution_result")
    op.drop_column("approvals", "executed_at")
    op.drop_column("approvals", "execution_status")
    op.drop_column("approvals", "idempotency_key")
