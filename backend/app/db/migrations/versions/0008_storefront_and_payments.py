"""Milestone 10: storefront listings, Stripe orders, signed delivery, external action log.

* ``financial_entries``: ``source`` may now be ``'stripe'``; new unique
  ``external_ref`` so automatically booked revenue/fees/refunds are idempotent.
* New business-scoped tables (PostgreSQL ``ENABLE`` + ``FORCE`` RLS):
  ``storefront_listings``, ``orders``, ``download_grants``, ``stripe_events``,
  ``external_actions``.
* ``storefront_routes``: public slug -> business lookup. RLS: anyone may read
  (slugs are public), only business/owner scope may write.

Revision ID: 0008_storefront_and_payments
Revises: 0007_finance_and_growth_agents
Create Date: 2026-12-15
"""

import sqlalchemy as sa
from alembic import op

revision = "0008_storefront_and_payments"
down_revision = "0007_finance_and_growth_agents"
branch_labels = None
depends_on = None

SCOPED_TABLES = (
    "storefront_listings",
    "orders",
    "download_grants",
    "stripe_events",
    "external_actions",
)
_OLD_SOURCES = "source IN ('manual', 'import')"
_NEW_SOURCES = "source IN ('manual', 'import', 'stripe')"


def _money(is_pg: bool) -> sa.types.TypeEngine:
    return sa.Numeric(14, 2) if is_pg else sa.Text()


def _num(is_pg: bool, col: str) -> str:
    return col if is_pg else f"CAST({col} AS NUMERIC)"


def _ts(name: str, nullable: bool = False, default: bool = False) -> sa.Column:
    return sa.Column(
        name,
        sa.DateTime(timezone=True),
        nullable=nullable,
        server_default=sa.func.now() if default else None,
    )


def _business_fk() -> sa.Column:
    return sa.Column(
        "business_id", sa.Uuid(), sa.ForeignKey("businesses.id", ondelete="RESTRICT"), nullable=False
    )


def upgrade() -> None:
    is_pg = op.get_bind().dialect.name == "postgresql"

    # --- financial_entries: stripe source + idempotent external reference ---
    if is_pg:
        op.drop_constraint("ck_financial_entries_source", "financial_entries", type_="check")
        op.create_check_constraint("ck_financial_entries_source", "financial_entries", _NEW_SOURCES)
        op.add_column("financial_entries", sa.Column("external_ref", sa.String(255), nullable=True))
        op.create_unique_constraint(
            "uq_financial_entries_external_ref", "financial_entries", ["external_ref"]
        )
    else:
        with op.batch_alter_table("financial_entries", recreate="always") as batch_op:
            batch_op.drop_constraint("ck_financial_entries_source", type_="check")
            batch_op.create_check_constraint("ck_financial_entries_source", _NEW_SOURCES)
            batch_op.add_column(sa.Column("external_ref", sa.String(255), nullable=True))
            batch_op.create_unique_constraint("uq_financial_entries_external_ref", ["external_ref"])

    op.create_table(
        "storefront_listings",
        sa.Column("id", sa.Uuid(), primary_key=True),
        _business_fk(),
        sa.Column("product_id", sa.Uuid(), nullable=True),
        sa.Column("approval_id", sa.Uuid(), nullable=False),
        sa.Column("slug", sa.String(120), nullable=False),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("headline", sa.String(300), nullable=True),
        sa.Column("description", sa.Text(), nullable=False, server_default=""),
        sa.Column("bullet_points", sa.JSON(), nullable=False),
        sa.Column("price", _money(is_pg), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("deliverable_ids", sa.JSON(), nullable=False),
        sa.Column("image_deliverable_id", sa.Uuid(), nullable=True),
        sa.Column("stripe_product_id", sa.String(255), nullable=False),
        sa.Column("stripe_price_id", sa.String(255), nullable=False),
        sa.Column("status", sa.String(32), nullable=False, server_default="live"),
        _ts("published_at"),
        _ts("unpublished_at", nullable=True),
        _ts("created_at", default=True),
        sa.UniqueConstraint("slug", name="uq_storefront_listings_slug"),
        sa.UniqueConstraint("approval_id", name="uq_storefront_listings_approval"),
        sa.UniqueConstraint("id", "business_id", name="uq_storefront_listings_id_business"),
        sa.ForeignKeyConstraint(
            ["approval_id"], ["approvals.id"], name="fk_storefront_listings_approval",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["product_id", "business_id"],
            ["products.id", "products.business_id"],
            name="fk_storefront_listings_product_same_business",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint("status IN ('live', 'unpublished')", name="ck_storefront_listings_status"),
        sa.CheckConstraint(f"{_num(is_pg, 'price')} > 0", name="ck_storefront_listings_price"),
        sa.CheckConstraint("length(currency) = 3", name="ck_storefront_listings_currency_len"),
    )
    op.create_index("ix_storefront_listings_business_id", "storefront_listings", ["business_id"])
    op.create_index("ix_storefront_listings_status", "storefront_listings", ["status"])
    op.create_index("ix_storefront_listings_product_id", "storefront_listings", ["product_id"])

    op.create_table(
        "storefront_routes",
        sa.Column("slug", sa.String(120), primary_key=True),
        _business_fk(),
        sa.Column("listing_id", sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(
            ["listing_id", "business_id"],
            ["storefront_listings.id", "storefront_listings.business_id"],
            name="fk_storefront_routes_listing_same_business",
            ondelete="RESTRICT",
        ),
    )
    op.create_index("ix_storefront_routes_business_id", "storefront_routes", ["business_id"])

    op.create_table(
        "orders",
        sa.Column("id", sa.Uuid(), primary_key=True),
        _business_fk(),
        sa.Column("listing_id", sa.Uuid(), nullable=False),
        sa.Column("product_id", sa.Uuid(), nullable=True),
        sa.Column("stripe_checkout_session_id", sa.String(255), nullable=False),
        sa.Column("stripe_payment_intent_id", sa.String(255), nullable=True),
        sa.Column("stripe_charge_id", sa.String(255), nullable=True),
        sa.Column("customer_email", sa.String(320), nullable=True),
        sa.Column("amount_total", _money(is_pg), nullable=False),
        sa.Column("amount_refunded", _money(is_pg), nullable=False, server_default="0"),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("fee_amount", _money(is_pg), nullable=True),
        sa.Column("fee_currency", sa.String(3), nullable=True),
        sa.Column("status", sa.String(32), nullable=False, server_default="paid"),
        sa.Column("delivery_status", sa.String(32), nullable=False, server_default="pending"),
        sa.Column("delivery_error", sa.Text(), nullable=True),
        _ts("delivered_at", nullable=True),
        _ts("paid_at"),
        _ts("created_at", default=True),
        sa.UniqueConstraint("stripe_checkout_session_id", name="uq_orders_checkout_session"),
        sa.UniqueConstraint("id", "business_id", name="uq_orders_id_business"),
        sa.ForeignKeyConstraint(
            ["listing_id", "business_id"],
            ["storefront_listings.id", "storefront_listings.business_id"],
            name="fk_orders_listing_same_business",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            "status IN ('paid', 'partially_refunded', 'refunded')", name="ck_orders_status"
        ),
        sa.CheckConstraint(
            "delivery_status IN ('pending', 'sent', 'failed', 'revoked')",
            name="ck_orders_delivery_status",
        ),
        sa.CheckConstraint(f"{_num(is_pg, 'amount_total')} >= 0", name="ck_orders_amount_total"),
        sa.CheckConstraint(
            f"{_num(is_pg, 'amount_refunded')} >= 0", name="ck_orders_amount_refunded"
        ),
    )
    op.create_index("ix_orders_business_id", "orders", ["business_id"])
    op.create_index("ix_orders_listing_id", "orders", ["listing_id"])
    op.create_index("ix_orders_status", "orders", ["status"])
    op.create_index("ix_orders_delivery_status", "orders", ["delivery_status"])
    op.create_index("ix_orders_created_at", "orders", ["created_at"])
    op.create_index("ix_orders_stripe_payment_intent_id", "orders", ["stripe_payment_intent_id"])
    op.create_index("ix_orders_stripe_charge_id", "orders", ["stripe_charge_id"])

    op.create_table(
        "download_grants",
        sa.Column("id", sa.Uuid(), primary_key=True),
        _business_fk(),
        sa.Column("order_id", sa.Uuid(), nullable=False),
        sa.Column("token_sha256", sa.String(64), nullable=False),
        _ts("expires_at"),
        sa.Column("max_downloads", sa.Integer(), nullable=False),
        sa.Column("download_count", sa.Integer(), nullable=False, server_default="0"),
        _ts("last_download_at", nullable=True),
        _ts("revoked_at", nullable=True),
        _ts("created_at", default=True),
        sa.ForeignKeyConstraint(
            ["order_id", "business_id"],
            ["orders.id", "orders.business_id"],
            name="fk_download_grants_order_same_business",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint("download_count >= 0", name="ck_download_grants_count"),
        sa.CheckConstraint("max_downloads >= 1", name="ck_download_grants_max"),
    )
    op.create_index("ix_download_grants_business_id", "download_grants", ["business_id"])
    op.create_index("ix_download_grants_order_id", "download_grants", ["order_id"])

    op.create_table(
        "stripe_events",
        sa.Column("id", sa.Uuid(), primary_key=True),
        _business_fk(),
        sa.Column("event_id", sa.String(255), nullable=False),
        sa.Column("event_type", sa.String(100), nullable=False),
        sa.Column("livemode", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("outcome", sa.String(100), nullable=False),
        _ts("processed_at"),
        sa.UniqueConstraint("event_id", name="uq_stripe_events_event_id"),
    )
    op.create_index("ix_stripe_events_business_id", "stripe_events", ["business_id"])

    op.create_table(
        "external_actions",
        sa.Column("id", sa.Uuid(), primary_key=True),
        _business_fk(),
        sa.Column("approval_id", sa.Uuid(), nullable=True),
        sa.Column("provider", sa.String(32), nullable=False),
        sa.Column("operation", sa.String(100), nullable=False),
        sa.Column("idempotency_key", sa.String(255), nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("external_id", sa.String(255), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        _ts("created_at", default=True),
        sa.CheckConstraint("status IN ('succeeded', 'failed')", name="ck_external_actions_status"),
    )
    op.create_index("ix_external_actions_business_id", "external_actions", ["business_id"])
    op.create_index("ix_external_actions_approval_id", "external_actions", ["approval_id"])
    op.create_index("ix_external_actions_idempotency_key", "external_actions", ["idempotency_key"])
    op.create_index("ix_external_actions_created_at", "external_actions", ["created_at"])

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
        op.execute("ALTER TABLE storefront_routes ENABLE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE storefront_routes FORCE ROW LEVEL SECURITY")
        # Public slugs are readable without a scope (anonymous storefront pages);
        # writes still require the owning business scope or the owner scope.
        op.execute(
            "CREATE POLICY rls_storefront_routes_public_read ON storefront_routes "
            "FOR SELECT USING (true)"
        )
        for verb, clause in (
            ("INSERT", "WITH CHECK"),
            ("UPDATE", "USING"),
            ("DELETE", "USING"),
        ):
            extra = (
                " WITH CHECK (app_is_owner_portfolio_scope() "
                "OR business_id = app_current_business_uuid())"
                if verb == "UPDATE"
                else ""
            )
            op.execute(
                f"CREATE POLICY rls_storefront_routes_{verb.lower()} ON storefront_routes "
                f"FOR {verb} {clause} (app_is_owner_portfolio_scope() "
                f"OR business_id = app_current_business_uuid()){extra}"
            )


def downgrade() -> None:
    is_pg = op.get_bind().dialect.name == "postgresql"
    if is_pg:
        for name in ("public_read", "insert", "update", "delete"):
            op.execute(f"DROP POLICY IF EXISTS rls_storefront_routes_{name} ON storefront_routes")
        for table in SCOPED_TABLES:
            op.execute(f"DROP POLICY IF EXISTS rls_{table}_isolation ON {table}")
    for table in ("external_actions", "stripe_events", "download_grants", "orders", "storefront_routes", "storefront_listings"):
        op.drop_table(table)

    op.execute("DELETE FROM financial_entries WHERE source = 'stripe'")
    if is_pg:
        op.drop_constraint("uq_financial_entries_external_ref", "financial_entries", type_="unique")
        op.drop_column("financial_entries", "external_ref")
        op.drop_constraint("ck_financial_entries_source", "financial_entries", type_="check")
        op.create_check_constraint("ck_financial_entries_source", "financial_entries", _OLD_SOURCES)
    else:
        with op.batch_alter_table("financial_entries", recreate="always") as batch_op:
            batch_op.drop_constraint("uq_financial_entries_external_ref", type_="unique")
            batch_op.drop_column("external_ref")
            batch_op.drop_constraint("ck_financial_entries_source", type_="check")
            batch_op.create_check_constraint("ck_financial_entries_source", _OLD_SOURCES)
