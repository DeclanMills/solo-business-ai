"""Milestone 8: Portfolio Manager orchestration, task lineage/dependencies,
Marketing Agent role, and business-scoped persistent memory.

* ``tasks``: ``parent_task_id`` (lineage), ``depends_on_task_id`` (dependency),
  ``priority`` (0-100, higher runs first) and ``workflow_depth`` (loop-prevention).
  On PostgreSQL both task references are same-business composite foreign keys.
* ``agent_runs.agent_role`` CHECK expanded to include ``'marketing'``.
* ``business_memory``: business-scoped long-term memory written by agents,
  with PostgreSQL ``ENABLE`` + ``FORCE ROW LEVEL SECURITY``.

Revision ID: 0006_orchestration_and_marketing
Revises: 0005_deliverables
Create Date: 2026-12-15
"""

import sqlalchemy as sa
from alembic import op

revision = "0006_orchestration_and_marketing"
down_revision = "0005_deliverables"
branch_labels = None
depends_on = None

_OLD_ROLES = "agent_role IN ('portfolio_manager', 'research', 'product')"
_NEW_ROLES = "agent_role IN ('portfolio_manager', 'research', 'product', 'marketing')"


def _replace_role_check(is_pg: bool, expression: str) -> None:
    if is_pg:
        op.drop_constraint("ck_agent_runs_role", "agent_runs", type_="check")
        op.create_check_constraint("ck_agent_runs_role", "agent_runs", expression)
        return
    # SQLite cannot ALTER a CHECK constraint: rebuild the table (no triggers or
    # inbound foreign keys reference agent_runs, so a batch rebuild is safe).
    with op.batch_alter_table("agent_runs", recreate="always") as batch_op:
        batch_op.drop_constraint("ck_agent_runs_role", type_="check")
        batch_op.create_check_constraint("ck_agent_runs_role", expression)


def upgrade() -> None:
    is_pg = op.get_bind().dialect.name == "postgresql"

    # --- 1. Task lineage, dependencies, priority, workflow depth ----------
    op.add_column("tasks", sa.Column("parent_task_id", sa.Uuid(), nullable=True))
    op.add_column("tasks", sa.Column("depends_on_task_id", sa.Uuid(), nullable=True))
    op.add_column(
        "tasks",
        sa.Column("priority", sa.Integer(), nullable=False, server_default="50"),
    )
    op.add_column(
        "tasks",
        sa.Column("workflow_depth", sa.Integer(), nullable=False, server_default="0"),
    )
    op.create_index("ix_tasks_parent_task_id", "tasks", ["parent_task_id"])
    op.create_index("ix_tasks_depends_on_task_id", "tasks", ["depends_on_task_id"])
    op.create_index("ix_tasks_priority", "tasks", ["priority"])

    if is_pg:
        op.create_foreign_key(
            "fk_tasks_parent_same_business",
            "tasks",
            "tasks",
            ["parent_task_id", "business_id"],
            ["id", "business_id"],
            ondelete="RESTRICT",
        )
        op.create_foreign_key(
            "fk_tasks_depends_on_same_business",
            "tasks",
            "tasks",
            ["depends_on_task_id", "business_id"],
            ["id", "business_id"],
            ondelete="RESTRICT",
        )
        op.create_check_constraint(
            "ck_tasks_priority_range", "tasks", "priority >= 0 AND priority <= 100"
        )
        op.create_check_constraint(
            "ck_tasks_workflow_depth", "tasks", "workflow_depth >= 0"
        )
        op.create_check_constraint(
            "ck_tasks_no_self_dependency",
            "tasks",
            "depends_on_task_id IS NULL OR depends_on_task_id <> id",
        )

    # --- 2. Marketing Agent role ------------------------------------------
    _replace_role_check(is_pg, _NEW_ROLES)

    # --- 3. Business-scoped persistent memory -----------------------------
    op.create_table(
        "business_memory",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "business_id",
            sa.Uuid(),
            sa.ForeignKey("businesses.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("source_task_id", sa.Uuid(), nullable=True),
        sa.Column("source_agent_role", sa.String(64), nullable=False),
        sa.Column("category", sa.String(64), nullable=False),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.ForeignKeyConstraint(
            ["source_task_id", "business_id"],
            ["tasks.id", "tasks.business_id"],
            name="fk_business_memory_task_same_business",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            "category IN ('research_finding', 'portfolio_decision', "
            "'product_decision', 'marketing_asset', 'owner_note')",
            name="ck_business_memory_category",
        ),
    )
    op.create_index("ix_business_memory_business_id", "business_memory", ["business_id"])
    op.create_index("ix_business_memory_created_at", "business_memory", ["created_at"])
    op.create_index(
        "ix_business_memory_source_task_id", "business_memory", ["source_task_id"]
    )

    if is_pg:
        op.execute("ALTER TABLE business_memory ENABLE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE business_memory FORCE ROW LEVEL SECURITY")
        op.execute(
            """
            CREATE POLICY rls_business_memory_isolation ON business_memory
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
    is_pg = op.get_bind().dialect.name == "postgresql"

    if is_pg:
        op.execute("DROP POLICY IF EXISTS rls_business_memory_isolation ON business_memory")
        op.execute("ALTER TABLE business_memory NO FORCE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE business_memory DISABLE ROW LEVEL SECURITY")
    op.drop_table("business_memory")

    op.execute("DELETE FROM agent_runs WHERE agent_role = 'marketing'")
    _replace_role_check(is_pg, _OLD_ROLES)

    if is_pg:
        op.drop_constraint("ck_tasks_no_self_dependency", "tasks", type_="check")
        op.drop_constraint("ck_tasks_workflow_depth", "tasks", type_="check")
        op.drop_constraint("ck_tasks_priority_range", "tasks", type_="check")
        op.drop_constraint("fk_tasks_depends_on_same_business", "tasks", type_="foreignkey")
        op.drop_constraint("fk_tasks_parent_same_business", "tasks", type_="foreignkey")
    op.drop_index("ix_tasks_priority", table_name="tasks")
    op.drop_index("ix_tasks_depends_on_task_id", table_name="tasks")
    op.drop_index("ix_tasks_parent_task_id", table_name="tasks")
    op.drop_column("tasks", "workflow_depth")
    op.drop_column("tasks", "priority")
    op.drop_column("tasks", "depends_on_task_id")
    op.drop_column("tasks", "parent_task_id")
