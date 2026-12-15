"""Milestone 2: core business schema, fixed-precision money, audit preservation, and PostgreSQL RLS.

* Adds ``businesses``, ``products``, ``tasks``, ``approvals``,
  ``financial_entries`` (actual revenue/expenses only) and ``ai_usage_costs``
  (estimated AI usage costs only).
* Uses fixed-precision decimal storage for every financial and cost column
  (native ``NUMERIC`` on PostgreSQL; exact quantized ``TEXT`` on SQLite —
  never floating-point).
* Enforces same-business referential integrity via composite foreign keys so
  no child record can reference a product or task in another business.
* Links ``audit_logs.business_id`` to ``businesses.id`` with ``ON DELETE RESTRICT``
  and blocks hard-deleting businesses so audit logs are preserved when
  businesses are archived.
* Enables and forces PostgreSQL Row-Level Security (fail-closed by default)
  with strict single-business isolation and an explicit owner-level portfolio
  view scope.

Revision ID: 0002_business_schema
Revises: 0001_foundation
Create Date: 2026-12-15
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0002_business_schema"
down_revision = "0001_foundation"
branch_labels = None
depends_on = None

BUSINESS_SCOPED_TABLES = (
    "products",
    "tasks",
    "approvals",
    "financial_entries",
    "ai_usage_costs",
)

PG_BUSINESS_DELETE_TRIGGERS = """
CREATE OR REPLACE FUNCTION businesses_prevent_delete() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'businesses rows cannot be deleted; set status to archived instead';
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER businesses_no_delete
    BEFORE DELETE ON businesses
    FOR EACH ROW EXECUTE FUNCTION businesses_prevent_delete();

CREATE TRIGGER businesses_no_truncate
    BEFORE TRUNCATE ON businesses
    FOR EACH STATEMENT EXECUTE FUNCTION businesses_prevent_delete();
"""

PG_RLS_FUNCTIONS = """
CREATE OR REPLACE FUNCTION app_is_owner_portfolio_scope() RETURNS boolean AS $$
BEGIN
    RETURN COALESCE(current_setting('app.scope_mode', true), '') = 'owner_all';
END;
$$ LANGUAGE plpgsql STABLE;

CREATE OR REPLACE FUNCTION app_current_business_uuid() RETURNS uuid AS $$
DECLARE
    raw_val text;
BEGIN
    IF COALESCE(current_setting('app.scope_mode', true), '') <> 'business' THEN
        RETURN NULL;
    END IF;
    raw_val := NULLIF(current_setting('app.current_business_id', true), '');
    IF raw_val IS NULL THEN
        RETURN NULL;
    END IF;
    RETURN raw_val::uuid;
EXCEPTION WHEN invalid_text_representation THEN
    RETURN NULL;
END;
$$ LANGUAGE plpgsql STABLE;
"""

SQLITE_TRIGGERS = [
    """
    CREATE TRIGGER businesses_no_delete BEFORE DELETE ON businesses
    BEGIN
        SELECT RAISE(ABORT, 'businesses rows cannot be deleted; set status to archived instead');
    END;
    """,
    """
    CREATE TRIGGER audit_logs_valid_business_id BEFORE INSERT ON audit_logs
    WHEN NEW.business_id IS NOT NULL
      AND NOT EXISTS (SELECT 1 FROM businesses WHERE id = NEW.business_id)
    BEGIN
        SELECT RAISE(ABORT, 'FOREIGN KEY constraint failed: audit_logs.business_id');
    END;
    """,
]


def _money_type(is_pg: bool, precision: int, scale: int) -> sa.types.TypeEngine:
    return sa.Numeric(precision, scale) if is_pg else sa.Text()


def _num_expr(is_pg: bool, col: str) -> str:
    return col if is_pg else f"CAST({col} AS NUMERIC)"


def upgrade() -> None:
    dialect = op.get_bind().dialect.name
    is_pg = dialect == "postgresql"
    if dialect not in ("postgresql", "sqlite"):  # pragma: no cover
        raise RuntimeError(f"Unsupported database dialect: {dialect}")

    json_type = sa.JSON().with_variant(JSONB(), "postgresql")

    # 1. businesses
    op.create_table(
        "businesses",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("slug", sa.String(80), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("status", sa.String(32), nullable=False, server_default="draft"),
        sa.Column("currency", sa.String(3), nullable=False, server_default="GBP"),
        sa.Column("monthly_budget_usd", _money_type(is_pg, 14, 2), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.UniqueConstraint("slug", name="uq_businesses_slug"),
        sa.CheckConstraint(
            "status IN ('draft', 'active', 'paused', 'archived')",
            name="ck_businesses_status",
        ),
        sa.CheckConstraint("length(currency) = 3", name="ck_businesses_currency_len"),
        sa.CheckConstraint(
            f"monthly_budget_usd IS NULL OR {_num_expr(is_pg, 'monthly_budget_usd')} >= 0",
            name="ck_businesses_monthly_budget_non_negative",
        ),
    )
    op.create_index("ix_businesses_slug", "businesses", ["slug"], unique=True)
    op.create_index("ix_businesses_status", "businesses", ["status"])

    # 2. products
    op.create_table(
        "products",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "business_id",
            sa.Uuid(),
            sa.ForeignKey("businesses.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("name", sa.String(160), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("status", sa.String(32), nullable=False, server_default="idea"),
        sa.Column("unit_price", _money_type(is_pg, 14, 2), nullable=True),
        sa.Column("currency", sa.String(3), nullable=False, server_default="GBP"),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.UniqueConstraint("id", "business_id", name="uq_products_id_business"),
        sa.CheckConstraint(
            "status IN ('idea', 'draft', 'active', 'paused', 'retired')",
            name="ck_products_status",
        ),
        sa.CheckConstraint("length(currency) = 3", name="ck_products_currency_len"),
        sa.CheckConstraint(
            f"unit_price IS NULL OR {_num_expr(is_pg, 'unit_price')} >= 0",
            name="ck_products_unit_price_non_negative",
        ),
    )
    op.create_index("ix_products_business_id", "products", ["business_id"])
    op.create_index("ix_products_status", "products", ["status"])

    # 3. tasks
    op.create_table(
        "tasks",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "business_id",
            sa.Uuid(),
            sa.ForeignKey("businesses.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("product_id", sa.Uuid(), nullable=True),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("task_type", sa.String(64), nullable=False),
        sa.Column("status", sa.String(32), nullable=False, server_default="queued"),
        sa.Column("assigned_agent", sa.String(64), nullable=True),
        sa.Column("cost_limit_usd", _money_type(is_pg, 14, 2), nullable=True),
        sa.Column("max_turns", sa.Integer(), nullable=False, server_default="10"),
        sa.Column("timeout_seconds", sa.Integer(), nullable=False, server_default="300"),
        sa.Column("retry_limit", sa.Integer(), nullable=False, server_default="2"),
        sa.Column("retry_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.UniqueConstraint("id", "business_id", name="uq_tasks_id_business"),
        sa.ForeignKeyConstraint(
            ["product_id", "business_id"],
            ["products.id", "products.business_id"],
            name="fk_tasks_product_same_business",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            "status IN ('queued', 'claimed', 'running', 'awaiting_approval', "
            "'completed', 'failed', 'cancelled')",
            name="ck_tasks_status",
        ),
        sa.CheckConstraint(
            f"cost_limit_usd IS NULL OR {_num_expr(is_pg, 'cost_limit_usd')} > 0",
            name="ck_tasks_cost_limit_positive",
        ),
        sa.CheckConstraint("max_turns >= 1", name="ck_tasks_max_turns"),
        sa.CheckConstraint("timeout_seconds >= 10", name="ck_tasks_timeout_seconds"),
        sa.CheckConstraint("retry_limit >= 0", name="ck_tasks_retry_limit"),
        sa.CheckConstraint("retry_count >= 0", name="ck_tasks_retry_count"),
    )
    op.create_index("ix_tasks_business_id", "tasks", ["business_id"])
    op.create_index("ix_tasks_product_id", "tasks", ["product_id"])
    op.create_index("ix_tasks_status", "tasks", ["status"])

    # 4. approvals
    op.create_table(
        "approvals",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "business_id",
            sa.Uuid(),
            sa.ForeignKey("businesses.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("task_id", sa.Uuid(), nullable=True),
        sa.Column("action_type", sa.String(100), nullable=False),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column("payload", json_type, nullable=False),
        sa.Column("status", sa.String(32), nullable=False, server_default="pending"),
        sa.Column("requested_by", sa.String(255), nullable=False),
        sa.Column("decided_by", sa.String(255), nullable=True),
        sa.Column("decision_reason", sa.Text(), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.ForeignKeyConstraint(
            ["task_id", "business_id"],
            ["tasks.id", "tasks.business_id"],
            name="fk_approvals_task_same_business",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'approved', 'rejected', 'expired')",
            name="ck_approvals_status",
        ),
    )
    op.create_index("ix_approvals_business_id", "approvals", ["business_id"])
    op.create_index("ix_approvals_task_id", "approvals", ["task_id"])
    op.create_index("ix_approvals_status", "approvals", ["status"])
    op.create_index("ix_approvals_created_at", "approvals", ["created_at"])

    # 5. financial_entries (ACTUAL revenue and expenses only)
    op.create_table(
        "financial_entries",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "business_id",
            sa.Uuid(),
            sa.ForeignKey("businesses.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("product_id", sa.Uuid(), nullable=True),
        sa.Column("entry_type", sa.String(16), nullable=False),
        sa.Column("amount", _money_type(is_pg, 14, 2), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False, server_default="GBP"),
        sa.Column("category", sa.String(100), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("source", sa.String(32), nullable=False, server_default="manual"),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.ForeignKeyConstraint(
            ["product_id", "business_id"],
            ["products.id", "products.business_id"],
            name="fk_financial_entries_product_same_business",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            "entry_type IN ('revenue', 'expense')", name="ck_financial_entries_type"
        ),
        sa.CheckConstraint(
            f"{_num_expr(is_pg, 'amount')} > 0",
            name="ck_financial_entries_amount_positive",
        ),
        sa.CheckConstraint("length(currency) = 3", name="ck_financial_entries_currency_len"),
        sa.CheckConstraint(
            "source IN ('manual', 'import')", name="ck_financial_entries_source"
        ),
    )
    op.create_index("ix_financial_entries_business_id", "financial_entries", ["business_id"])
    op.create_index("ix_financial_entries_product_id", "financial_entries", ["product_id"])
    op.create_index("ix_financial_entries_entry_type", "financial_entries", ["entry_type"])
    op.create_index("ix_financial_entries_occurred_at", "financial_entries", ["occurred_at"])

    # 6. ai_usage_costs (ESTIMATED AI usage costs only; strictly separate)
    op.create_table(
        "ai_usage_costs",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "business_id",
            sa.Uuid(),
            sa.ForeignKey("businesses.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("task_id", sa.Uuid(), nullable=True),
        sa.Column("provider", sa.String(64), nullable=False),
        sa.Column("model", sa.String(128), nullable=False),
        sa.Column("input_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("output_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("estimated_cost_usd", _money_type(is_pg, 12, 6), nullable=False),
        sa.Column("trace_id", sa.String(255), nullable=True),
        sa.Column(
            "recorded_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.ForeignKeyConstraint(
            ["task_id", "business_id"],
            ["tasks.id", "tasks.business_id"],
            name="fk_ai_usage_costs_task_same_business",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint("input_tokens >= 0", name="ck_ai_usage_costs_input_tokens"),
        sa.CheckConstraint("output_tokens >= 0", name="ck_ai_usage_costs_output_tokens"),
        sa.CheckConstraint(
            f"{_num_expr(is_pg, 'estimated_cost_usd')} >= 0",
            name="ck_ai_usage_costs_cost_non_negative",
        ),
    )
    op.create_index("ix_ai_usage_costs_business_id", "ai_usage_costs", ["business_id"])
    op.create_index("ix_ai_usage_costs_task_id", "ai_usage_costs", ["task_id"])
    op.create_index("ix_ai_usage_costs_trace_id", "ai_usage_costs", ["trace_id"])
    op.create_index("ix_ai_usage_costs_recorded_at", "ai_usage_costs", ["recorded_at"])

    # 7. Link audit_logs.business_id -> businesses.id and protect businesses from hard delete
    if is_pg:
        op.create_foreign_key(
            "fk_audit_logs_business_id",
            "audit_logs",
            "businesses",
            ["business_id"],
            ["id"],
            ondelete="RESTRICT",
        )
        op.execute(PG_BUSINESS_DELETE_TRIGGERS)
        op.execute(PG_RLS_FUNCTIONS)

        # Enable and force RLS on businesses
        op.execute("ALTER TABLE businesses ENABLE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE businesses FORCE ROW LEVEL SECURITY")
        op.execute(
            """
            CREATE POLICY rls_businesses_select ON businesses
                FOR SELECT
                USING (app_is_owner_portfolio_scope() OR id = app_current_business_uuid())
            """
        )
        op.execute(
            """
            CREATE POLICY rls_businesses_insert ON businesses
                FOR INSERT
                WITH CHECK (app_is_owner_portfolio_scope())
            """
        )
        op.execute(
            """
            CREATE POLICY rls_businesses_update ON businesses
                FOR UPDATE
                USING (app_is_owner_portfolio_scope())
                WITH CHECK (app_is_owner_portfolio_scope())
            """
        )

        # Enable and force RLS on all business-scoped tables
        for table in BUSINESS_SCOPED_TABLES:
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

        # Enable and force RLS on audit_logs (SELECT and INSERT only; UPDATE/DELETE also blocked by triggers)
        op.execute("ALTER TABLE audit_logs ENABLE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE audit_logs FORCE ROW LEVEL SECURITY")
        op.execute(
            """
            CREATE POLICY rls_audit_logs_select ON audit_logs
                FOR SELECT
                USING (
                    app_is_owner_portfolio_scope()
                    OR business_id = app_current_business_uuid()
                )
            """
        )
        op.execute(
            """
            CREATE POLICY rls_audit_logs_insert ON audit_logs
                FOR INSERT
                WITH CHECK (
                    app_is_owner_portfolio_scope()
                    OR business_id = app_current_business_uuid()
                )
            """
        )
    else:
        for statement in SQLITE_TRIGGERS:
            op.execute(statement)


def downgrade() -> None:
    dialect = op.get_bind().dialect.name
    if dialect == "postgresql":
        op.execute("DROP POLICY IF EXISTS rls_audit_logs_insert ON audit_logs")
        op.execute("DROP POLICY IF EXISTS rls_audit_logs_select ON audit_logs")
        op.execute("ALTER TABLE audit_logs NO FORCE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE audit_logs DISABLE ROW LEVEL SECURITY")

        for table in reversed(BUSINESS_SCOPED_TABLES):
            op.execute(f"DROP POLICY IF EXISTS rls_{table}_isolation ON {table}")
            op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
            op.execute(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY")

        op.execute("DROP POLICY IF EXISTS rls_businesses_update ON businesses")
        op.execute("DROP POLICY IF EXISTS rls_businesses_insert ON businesses")
        op.execute("DROP POLICY IF EXISTS rls_businesses_select ON businesses")
        op.execute("ALTER TABLE businesses NO FORCE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE businesses DISABLE ROW LEVEL SECURITY")

        op.execute("DROP FUNCTION IF EXISTS app_current_business_uuid()")
        op.execute("DROP FUNCTION IF EXISTS app_is_owner_portfolio_scope()")

        op.execute("DROP TRIGGER IF EXISTS businesses_no_truncate ON businesses")
        op.execute("DROP TRIGGER IF EXISTS businesses_no_delete ON businesses")
        op.execute("DROP FUNCTION IF EXISTS businesses_prevent_delete()")
        op.drop_constraint("fk_audit_logs_business_id", "audit_logs", type_="foreignkey")
    elif dialect == "sqlite":
        op.execute("DROP TRIGGER IF EXISTS audit_logs_valid_business_id")
        op.execute("DROP TRIGGER IF EXISTS businesses_no_delete")

    op.drop_table("ai_usage_costs")
    op.drop_table("financial_entries")
    op.drop_table("approvals")
    op.drop_table("tasks")
    op.drop_table("products")
    op.drop_table("businesses")
