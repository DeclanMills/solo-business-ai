"""Milestone 4: agent_runs table with same-business FK, fixed-precision cost, and PostgreSQL RLS.

Revision ID: 0004_agent_runs
Revises: 0003_approval_governance
Create Date: 2026-12-15
"""

import sqlalchemy as sa
from alembic import op

revision = "0004_agent_runs"
down_revision = "0003_approval_governance"
branch_labels = None
depends_on = None


def upgrade() -> None:
    dialect = op.get_bind().dialect.name
    is_pg = dialect == "postgresql"
    cost_type = sa.Numeric(12, 6) if is_pg else sa.Text()
    cost_expr = "total_estimated_cost_usd" if is_pg else "CAST(total_estimated_cost_usd AS NUMERIC)"

    op.create_table(
        "agent_runs",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "business_id",
            sa.Uuid(),
            sa.ForeignKey("businesses.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("task_id", sa.Uuid(), nullable=False),
        sa.Column("agent_role", sa.String(64), nullable=False),
        sa.Column("provider", sa.String(64), nullable=False),
        sa.Column("model", sa.String(128), nullable=False),
        sa.Column("status", sa.String(32), nullable=False, server_default="running"),
        sa.Column("turns_used", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("total_input_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("total_output_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column(
            "total_estimated_cost_usd",
            cost_type,
            nullable=False,
            server_default="0.000000",
        ),
        sa.Column("output_summary", sa.Text(), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("trace_id", sa.String(255), nullable=True),
        sa.Column(
            "started_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["task_id", "business_id"],
            ["tasks.id", "tasks.business_id"],
            name="fk_agent_runs_task_same_business",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            "agent_role IN ('portfolio_manager', 'research', 'product')",
            name="ck_agent_runs_role",
        ),
        sa.CheckConstraint(
            "status IN ('running', 'completed', 'awaiting_approval', "
            "'halted_emergency_stop', 'halted_business_paused', "
            "'failed_cost_limit', 'failed_max_turns', 'failed_timeout', 'failed_error')",
            name="ck_agent_runs_status",
        ),
        sa.CheckConstraint("turns_used >= 0", name="ck_agent_runs_turns_used"),
        sa.CheckConstraint("total_input_tokens >= 0", name="ck_agent_runs_input_tokens"),
        sa.CheckConstraint("total_output_tokens >= 0", name="ck_agent_runs_output_tokens"),
        sa.CheckConstraint(
            f"{cost_expr} >= 0", name="ck_agent_runs_cost_non_negative"
        ),
    )
    op.create_index("ix_agent_runs_business_id", "agent_runs", ["business_id"])
    op.create_index("ix_agent_runs_task_id", "agent_runs", ["task_id"])
    op.create_index("ix_agent_runs_status", "agent_runs", ["status"])
    op.create_index("ix_agent_runs_trace_id", "agent_runs", ["trace_id"])
    op.create_index("ix_agent_runs_started_at", "agent_runs", ["started_at"])

    if is_pg:
        op.execute("ALTER TABLE agent_runs ENABLE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE agent_runs FORCE ROW LEVEL SECURITY")
        op.execute(
            """
            CREATE POLICY rls_agent_runs_isolation ON agent_runs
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
        op.execute("DROP POLICY IF EXISTS rls_agent_runs_isolation ON agent_runs")
        op.execute("ALTER TABLE agent_runs NO FORCE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE agent_runs DISABLE ROW LEVEL SECURITY")
    op.drop_table("agent_runs")
