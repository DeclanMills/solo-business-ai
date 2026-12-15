"""Milestone 9: deterministic Finance Agent and Growth Agent roles.

* ``agent_runs.agent_role`` CHECK expanded with ``'finance'`` and ``'growth'``.
* ``business_memory.category`` CHECK expanded with ``'finance_report'`` and
  ``'growth_proposal'``.

On SQLite a CHECK constraint cannot be altered, so both tables are rebuilt in
batch mode (no triggers or inbound foreign keys reference either table). On
PostgreSQL the constraints are dropped and recreated; RLS policies are untouched.

Revision ID: 0007_finance_and_growth_agents
Revises: 0006_orchestration_and_marketing
Create Date: 2026-12-15
"""

from alembic import op

revision = "0007_finance_and_growth_agents"
down_revision = "0006_orchestration_and_marketing"
branch_labels = None
depends_on = None

_OLD_ROLES = "agent_role IN ('portfolio_manager', 'research', 'product', 'marketing')"
_NEW_ROLES = (
    "agent_role IN ('portfolio_manager', 'research', 'product', 'marketing', "
    "'finance', 'growth')"
)
_OLD_CATEGORIES = (
    "category IN ('research_finding', 'portfolio_decision', "
    "'product_decision', 'marketing_asset', 'owner_note')"
)
_NEW_CATEGORIES = (
    "category IN ('research_finding', 'portfolio_decision', "
    "'product_decision', 'marketing_asset', 'owner_note', "
    "'finance_report', 'growth_proposal')"
)


def _replace_check(is_pg: bool, table: str, name: str, expression: str) -> None:
    if is_pg:
        op.drop_constraint(name, table, type_="check")
        op.create_check_constraint(name, table, expression)
        return
    with op.batch_alter_table(table, recreate="always") as batch_op:
        batch_op.drop_constraint(name, type_="check")
        batch_op.create_check_constraint(name, expression)


def upgrade() -> None:
    is_pg = op.get_bind().dialect.name == "postgresql"
    _replace_check(is_pg, "agent_runs", "ck_agent_runs_role", _NEW_ROLES)
    _replace_check(is_pg, "business_memory", "ck_business_memory_category", _NEW_CATEGORIES)


def downgrade() -> None:
    is_pg = op.get_bind().dialect.name == "postgresql"
    op.execute(
        "DELETE FROM business_memory WHERE category IN ('finance_report', 'growth_proposal')"
    )
    _replace_check(is_pg, "business_memory", "ck_business_memory_category", _OLD_CATEGORIES)
    op.execute("DELETE FROM agent_runs WHERE agent_role IN ('finance', 'growth')")
    _replace_check(is_pg, "agent_runs", "ck_agent_runs_role", _OLD_ROLES)
