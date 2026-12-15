"""Milestone 7: business-scoped deliverables table with version history, validation report, and PostgreSQL RLS.

Revision ID: 0005_deliverables
Revises: 0004_agent_runs
Create Date: 2026-12-15
"""

import sqlalchemy as sa
from alembic import op

revision = "0005_deliverables"
down_revision = "0004_agent_runs"
branch_labels = None
depends_on = None


def upgrade() -> None:
    dialect = op.get_bind().dialect.name
    is_pg = dialect == "postgresql"

    # Composite unique index on approvals(id, business_id) so same-business FK is valid on SQLite & PostgreSQL
    op.create_index(
        "uq_approvals_id_business_id",
        "approvals",
        ["id", "business_id"],
        unique=True,
    )

    op.create_table(
        "deliverables",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "business_id",
            sa.Uuid(),
            sa.ForeignKey("businesses.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("originating_task_id", sa.Uuid(), nullable=True),
        sa.Column("approval_id", sa.Uuid(), nullable=True),
        sa.Column("generator_key", sa.String(64), nullable=False),
        sa.Column("variant", sa.String(32), nullable=False, server_default="standard"),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("file_name", sa.String(255), nullable=False),
        sa.Column("mime_type", sa.String(128), nullable=False),
        sa.Column("file_size_bytes", sa.Integer(), nullable=False),
        sa.Column("storage_path", sa.String(500), nullable=False),
        sa.Column("sha256_hex", sa.String(64), nullable=False),
        sa.Column(
            "validation_status", sa.String(32), nullable=False, server_default="passed"
        ),
        sa.Column("validation_report", sa.JSON(), nullable=False),
        sa.Column(
            "approval_status",
            sa.String(32),
            nullable=False,
            server_default="pending_approval",
        ),
        sa.Column("metadata_json", sa.JSON(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.ForeignKeyConstraint(
            ["originating_task_id", "business_id"],
            ["tasks.id", "tasks.business_id"],
            name="fk_deliverables_task_same_business",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["approval_id", "business_id"],
            ["approvals.id", "approvals.business_id"],
            name="fk_deliverables_approval_same_business",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint(
            "business_id",
            "generator_key",
            "variant",
            "version",
            name="uq_deliverables_business_gen_variant_version",
        ),
        sa.CheckConstraint("version >= 1", name="ck_deliverables_version_positive"),
        sa.CheckConstraint(
            "file_size_bytes >= 0", name="ck_deliverables_size_non_negative"
        ),
        sa.CheckConstraint(
            "validation_status IN ('passed', 'failed')",
            name="ck_deliverables_validation_status",
        ),
        sa.CheckConstraint(
            "approval_status IN ('draft', 'pending_approval', 'approved', 'rejected')",
            name="ck_deliverables_approval_status",
        ),
    )
    op.create_index("ix_deliverables_business_id", "deliverables", ["business_id"])
    op.create_index(
        "ix_deliverables_originating_task_id", "deliverables", ["originating_task_id"]
    )
    op.create_index("ix_deliverables_approval_id", "deliverables", ["approval_id"])
    op.create_index("ix_deliverables_generator_key", "deliverables", ["generator_key"])
    op.create_index("ix_deliverables_created_at", "deliverables", ["created_at"])

    if is_pg:
        op.execute("ALTER TABLE deliverables ENABLE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE deliverables FORCE ROW LEVEL SECURITY")
        op.execute(
            """
            CREATE POLICY rls_deliverables_isolation ON deliverables
                FOR ALL
                USING (
                    app_is_owner_portfolio_scope()
                    OR business_id = app_current_business_uuid()
                )
                WITH CHECK (
                    app_is_owner_portfolio_scope()
                    OR business_id = app_current_business_uuid()
                )
            """
        )


def downgrade() -> None:
    dialect = op.get_bind().dialect.name
    if dialect == "postgresql":
        op.execute("DROP POLICY IF EXISTS rls_deliverables_isolation ON deliverables")
        op.execute("ALTER TABLE deliverables NO FORCE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE deliverables DISABLE ROW LEVEL SECURITY")
    op.drop_table("deliverables")
    op.drop_index("uq_approvals_id_business_id", table_name="approvals")
