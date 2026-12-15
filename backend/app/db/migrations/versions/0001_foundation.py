"""Milestone 1 foundation: system_state and append-only audit_logs.

* Creates the singleton ``system_state`` row with the emergency stop ACTIVE.
* Records the initial state in ``audit_logs``.
* Installs database triggers that make ``audit_logs`` append-only and stop
  the ``system_state`` row from being deleted (PostgreSQL and SQLite).

Revision ID: 0001_foundation
Revises:
Create Date: 2026-12-15
"""

import uuid
from datetime import datetime, timezone

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0001_foundation"
down_revision = None
branch_labels = None
depends_on = None

INITIAL_STOP_REASON = (
    "Initial setup: emergency stop is active by default. Agent execution and "
    "external actions stay disabled until explicitly enabled."
)

PG_TRIGGERS = """
CREATE OR REPLACE FUNCTION audit_logs_prevent_modification() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION USING MESSAGE = 'audit_logs is append-only: ' || TG_OP || ' is not permitted';
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER audit_logs_no_update_delete
    BEFORE UPDATE OR DELETE ON audit_logs
    FOR EACH ROW EXECUTE FUNCTION audit_logs_prevent_modification();

CREATE TRIGGER audit_logs_no_truncate
    BEFORE TRUNCATE ON audit_logs
    FOR EACH STATEMENT EXECUTE FUNCTION audit_logs_prevent_modification();

CREATE OR REPLACE FUNCTION system_state_prevent_delete() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'system_state row cannot be deleted';
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER system_state_no_delete
    BEFORE DELETE ON system_state
    FOR EACH ROW EXECUTE FUNCTION system_state_prevent_delete();

CREATE TRIGGER system_state_no_truncate
    BEFORE TRUNCATE ON system_state
    FOR EACH STATEMENT EXECUTE FUNCTION system_state_prevent_delete();
"""

SQLITE_TRIGGERS = [
    """
    CREATE TRIGGER audit_logs_no_update BEFORE UPDATE ON audit_logs
    BEGIN SELECT RAISE(ABORT, 'audit_logs is append-only: UPDATE is not permitted'); END;
    """,
    """
    CREATE TRIGGER audit_logs_no_delete BEFORE DELETE ON audit_logs
    BEGIN SELECT RAISE(ABORT, 'audit_logs is append-only: DELETE is not permitted'); END;
    """,
    """
    CREATE TRIGGER system_state_no_delete BEFORE DELETE ON system_state
    BEGIN SELECT RAISE(ABORT, 'system_state row cannot be deleted'); END;
    """,
]


def upgrade() -> None:
    system_state = op.create_table(
        "system_state",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "emergency_stop_active", sa.Boolean(), nullable=False, server_default=sa.true()
        ),
        sa.Column("stop_reason", sa.Text(), nullable=True),
        sa.Column("updated_by", sa.String(255), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("id = 1", name="ck_system_state_singleton"),
    )

    audit_logs = op.create_table(
        "audit_logs",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("business_id", sa.Uuid(), nullable=True),
        sa.Column("actor_type", sa.String(32), nullable=False),
        sa.Column("actor_id", sa.String(255), nullable=True),
        sa.Column("event_type", sa.String(100), nullable=False),
        sa.Column("target_type", sa.String(100), nullable=True),
        sa.Column("target_id", sa.String(255), nullable=True),
        sa.Column("details", sa.JSON().with_variant(JSONB(), "postgresql"), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint(
            "actor_type IN ('owner', 'agent', 'system')", name="ck_audit_logs_actor_type"
        ),
    )
    op.create_index("ix_audit_logs_business_id", "audit_logs", ["business_id"])
    op.create_index("ix_audit_logs_event_type", "audit_logs", ["event_type"])
    op.create_index("ix_audit_logs_created_at", "audit_logs", ["created_at"])

    now = datetime.now(timezone.utc)
    op.bulk_insert(
        system_state,
        [
            {
                "id": 1,
                "emergency_stop_active": True,
                "stop_reason": INITIAL_STOP_REASON,
                "updated_by": "system",
                "updated_at": now,
            }
        ],
    )
    op.bulk_insert(
        audit_logs,
        [
            {
                "id": uuid.uuid4(),
                "business_id": None,
                "actor_type": "system",
                "actor_id": "migration:0001_foundation",
                "event_type": "emergency_stop.initialized",
                "target_type": "system_state",
                "target_id": "1",
                "details": {"active": True, "reason": INITIAL_STOP_REASON},
                "created_at": now,
            }
        ],
    )

    dialect = op.get_bind().dialect.name
    if dialect == "postgresql":
        op.execute(PG_TRIGGERS)
    elif dialect == "sqlite":
        for statement in SQLITE_TRIGGERS:
            op.execute(statement)
    else:  # pragma: no cover
        raise RuntimeError(f"Unsupported database dialect: {dialect}")


def downgrade() -> None:
    dialect = op.get_bind().dialect.name
    if dialect == "postgresql":
        op.execute("DROP TRIGGER IF EXISTS system_state_no_truncate ON system_state")
        op.execute("DROP TRIGGER IF EXISTS system_state_no_delete ON system_state")
        op.execute("DROP TRIGGER IF EXISTS audit_logs_no_truncate ON audit_logs")
        op.execute("DROP TRIGGER IF EXISTS audit_logs_no_update_delete ON audit_logs")
        op.execute("DROP FUNCTION IF EXISTS system_state_prevent_delete()")
        op.execute("DROP FUNCTION IF EXISTS audit_logs_prevent_modification()")
    elif dialect == "sqlite":
        for name in ("audit_logs_no_update", "audit_logs_no_delete", "system_state_no_delete"):
            op.execute(f"DROP TRIGGER IF EXISTS {name}")

    op.drop_index("ix_audit_logs_created_at", table_name="audit_logs")
    op.drop_index("ix_audit_logs_event_type", table_name="audit_logs")
    op.drop_index("ix_audit_logs_business_id", table_name="audit_logs")
    op.drop_table("audit_logs")
    op.drop_table("system_state")
