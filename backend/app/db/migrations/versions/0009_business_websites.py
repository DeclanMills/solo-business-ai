"""Milestone 11: per-business websites (Website Agent) and custom domains.

* ``agent_runs.agent_role`` CHECK gains ``'website'``.
* New business-scoped tables with PostgreSQL ``ENABLE`` + ``FORCE`` RLS:
  ``website_versions`` (versioned site spec, draft/pending/live/superseded)
  and ``business_domains`` (custom hostnames, primary flag, status check).
* ``website_routes``: public ``slug:<business-slug>`` / ``host:<hostname>`` ->
  business lookup. RLS: anyone may read (routing data is public), only the
  owning business scope or the owner scope may write.

Revision ID: 0009_business_websites
Revises: 0008_storefront_and_payments
Create Date: 2026-12-15
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0009_business_websites"
down_revision = "0008_storefront_and_payments"
branch_labels = None
depends_on = None

_JSON = sa.JSON().with_variant(JSONB(), "postgresql")
SCOPED_TABLES = ("website_versions", "business_domains")
_OLD_ROLES = (
    "agent_role IN ('portfolio_manager', 'research', 'product', 'marketing', "
    "'finance', 'growth')"
)
_NEW_ROLES = (
    "agent_role IN ('portfolio_manager', 'research', 'product', 'marketing', "
    "'finance', 'growth', 'website')"
)


def _replace_role_check(is_pg: bool, expression: str) -> None:
    if is_pg:
        op.drop_constraint("ck_agent_runs_role", "agent_runs", type_="check")
        op.create_check_constraint("ck_agent_runs_role", "agent_runs", expression)
        return
    with op.batch_alter_table("agent_runs", recreate="always") as batch_op:
        batch_op.drop_constraint("ck_agent_runs_role", type_="check")
        batch_op.create_check_constraint("ck_agent_runs_role", expression)


def _business_fk() -> sa.Column:
    return sa.Column(
        "business_id", sa.Uuid(), sa.ForeignKey("businesses.id", ondelete="RESTRICT"), nullable=False
    )


def upgrade() -> None:
    is_pg = op.get_bind().dialect.name == "postgresql"
    _replace_role_check(is_pg, _NEW_ROLES)

    op.create_table(
        "website_versions",
        sa.Column("id", sa.Uuid(), primary_key=True),
        _business_fk(),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("spec", _JSON,
                  nullable=False),
        sa.Column("status", sa.String(32), nullable=False, server_default="draft"),
        sa.Column("source_task_id", sa.Uuid(), nullable=True),
        sa.Column("approval_id", sa.Uuid(), nullable=True),
        sa.Column("created_by", sa.String(255), nullable=False),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("business_id", "version", name="uq_website_versions_business_version"),
        sa.UniqueConstraint("id", "business_id", name="uq_website_versions_id_business"),
        sa.CheckConstraint(
            "status IN ('draft', 'pending', 'live', 'superseded')", name="ck_website_versions_status"
        ),
        sa.CheckConstraint("version >= 1", name="ck_website_versions_version"),
    )
    op.create_index("ix_website_versions_business_id", "website_versions", ["business_id"])
    op.create_index("ix_website_versions_status", "website_versions", ["status"])
    op.create_index("ix_website_versions_source_task_id", "website_versions", ["source_task_id"])
    op.create_index("ix_website_versions_approval_id", "website_versions", ["approval_id"])
    # At most one live version per business, enforced by the database
    # (partial unique index: supported by both PostgreSQL and SQLite).
    op.execute(
        "CREATE UNIQUE INDEX uq_website_versions_one_live ON website_versions (business_id) "
        "WHERE status = 'live'"
    )

    op.create_table(
        "business_domains",
        sa.Column("id", sa.Uuid(), primary_key=True),
        _business_fk(),
        sa.Column("hostname", sa.String(253), nullable=False),
        sa.Column("status", sa.String(32), nullable=False, server_default="pending_approval"),
        sa.Column("is_primary", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("approval_id", sa.Uuid(), nullable=True),
        sa.Column("check_status", sa.String(32), nullable=False, server_default="unchecked"),
        sa.Column("check_detail", _JSON,
                  nullable=False),
        sa.Column("last_checked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("hostname", name="uq_business_domains_hostname"),
        sa.CheckConstraint(
            "status IN ('pending_approval', 'active', 'rejected', 'removed')",
            name="ck_business_domains_status",
        ),
        sa.CheckConstraint(
            "check_status IN ('unchecked', 'dns_ok', 'live', 'failed')",
            name="ck_business_domains_check_status",
        ),
        sa.CheckConstraint("hostname = lower(hostname)", name="ck_business_domains_hostname_lower"),
    )
    op.create_index("ix_business_domains_business_id", "business_domains", ["business_id"])
    op.create_index("ix_business_domains_approval_id", "business_domains", ["approval_id"])

    op.create_table(
        "website_routes",
        sa.Column("route_key", sa.String(300), primary_key=True),
        _business_fk(),
        sa.Column("business_slug", sa.String(80), nullable=False),
    )
    op.create_index("ix_website_routes_business_id", "website_routes", ["business_id"])

    if is_pg:
        for table in SCOPED_TABLES:
            op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
            op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
            op.execute(
                f"""
                CREATE POLICY rls_{table}_isolation ON {table}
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
        op.execute("ALTER TABLE website_routes ENABLE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE website_routes FORCE ROW LEVEL SECURITY")
        op.execute(
            "CREATE POLICY rls_website_routes_public_read ON website_routes FOR SELECT USING (true)"
        )
        scope = "(app_is_owner_portfolio_scope() OR business_id = app_current_business_uuid())"
        op.execute(f"CREATE POLICY rls_website_routes_insert ON website_routes FOR INSERT WITH CHECK {scope}")
        op.execute(
            f"CREATE POLICY rls_website_routes_update ON website_routes FOR UPDATE USING {scope} "
            f"WITH CHECK {scope}"
        )
        op.execute(f"CREATE POLICY rls_website_routes_delete ON website_routes FOR DELETE USING {scope}")


def downgrade() -> None:
    is_pg = op.get_bind().dialect.name == "postgresql"
    if is_pg:
        for name in ("public_read", "insert", "update", "delete"):
            op.execute(f"DROP POLICY IF EXISTS rls_website_routes_{name} ON website_routes")
        for table in SCOPED_TABLES:
            op.execute(f"DROP POLICY IF EXISTS rls_{table}_isolation ON {table}")
    op.drop_table("website_routes")
    op.drop_table("business_domains")
    op.execute("DROP INDEX IF EXISTS uq_website_versions_one_live")
    op.drop_table("website_versions")
    op.execute("DELETE FROM agent_runs WHERE agent_role = 'website'")
    _replace_role_check(is_pg, _OLD_ROLES)
