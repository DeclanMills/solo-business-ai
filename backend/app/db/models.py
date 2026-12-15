"""ORM models for Solo Business AI (Milestones 1 and 2).

The schema itself (including triggers, composite foreign keys and PostgreSQL
Row-Level Security policies) is owned by the Alembic migrations, not by
``Base.metadata.create_all``.

Financial separation rule
-------------------------
* ``financial_entries`` stores **actual** revenue and expenses only
  (fixed-precision ``NUMERIC(14, 2)``).
* ``ai_usage_costs`` stores **estimated** AI model usage costs only
  (fixed-precision ``NUMERIC(12, 6)``).
These two tables are never mixed.
"""

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from app.db.types import FixedDecimal

SYSTEM_STATE_ID = 1

JSONType = sa.JSON().with_variant(JSONB(), "postgresql")

BUSINESS_STATUSES = ("draft", "active", "paused", "archived")
PRODUCT_STATUSES = ("idea", "draft", "active", "paused", "retired")
TASK_STATUSES = (
    "queued",
    "claimed",
    "running",
    "awaiting_approval",
    "completed",
    "failed",
    "cancelled",
)
APPROVAL_STATUSES = ("pending", "approved", "rejected", "expired")
APPROVAL_EXECUTION_STATUSES = ("not_executed", "executed", "blocked", "failed")
FINANCIAL_ENTRY_TYPES = ("revenue", "expense")
FINANCIAL_ENTRY_SOURCES = ("manual", "import")
AGENT_ROLES = ("portfolio_manager", "research", "product", "marketing", "finance", "growth")
MEMORY_CATEGORIES = (
    "research_finding",
    "portfolio_decision",
    "product_decision",
    "marketing_asset",
    "owner_note",
    "finance_report",
    "growth_proposal",
)
AGENT_RUN_STATUSES = (
    "running",
    "completed",
    "awaiting_approval",
    "halted_emergency_stop",
    "halted_business_paused",
    "failed_cost_limit",
    "failed_max_turns",
    "failed_timeout",
    "failed_error",
)


class Base(DeclarativeBase):
    pass


class SystemState(Base):
    __tablename__ = "system_state"
    __table_args__ = (sa.CheckConstraint("id = 1", name="ck_system_state_singleton"),)

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    emergency_stop_active: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, server_default=sa.true()
    )
    stop_reason: Mapped[str | None] = mapped_column(sa.Text)
    updated_by: Mapped[str | None] = mapped_column(sa.String(255))
    updated_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)


class Business(Base):
    __tablename__ = "businesses"
    __table_args__ = (
        sa.CheckConstraint(
            "status IN ('draft', 'active', 'paused', 'archived')",
            name="ck_businesses_status",
        ),
        sa.CheckConstraint("length(currency) = 3", name="ck_businesses_currency_len"),
    )

    id: Mapped[uuid.UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(sa.String(120), nullable=False)
    slug: Mapped[str] = mapped_column(sa.String(80), nullable=False, unique=True, index=True)
    description: Mapped[str | None] = mapped_column(sa.Text)
    status: Mapped[str] = mapped_column(sa.String(32), nullable=False, default="draft", index=True)
    currency: Mapped[str] = mapped_column(sa.String(3), nullable=False, default="GBP")
    monthly_budget_usd: Mapped[Decimal | None] = mapped_column(FixedDecimal(14, 2))
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
    )


class Product(Base):
    __tablename__ = "products"
    __table_args__ = (
        sa.UniqueConstraint("id", "business_id", name="uq_products_id_business"),
        sa.CheckConstraint(
            "status IN ('idea', 'draft', 'active', 'paused', 'retired')",
            name="ck_products_status",
        ),
        sa.CheckConstraint("length(currency) = 3", name="ck_products_currency_len"),
    )

    id: Mapped[uuid.UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid.uuid4)
    business_id: Mapped[uuid.UUID] = mapped_column(
        sa.Uuid, sa.ForeignKey("businesses.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(sa.String(160), nullable=False)
    description: Mapped[str | None] = mapped_column(sa.Text)
    status: Mapped[str] = mapped_column(sa.String(32), nullable=False, default="idea", index=True)
    unit_price: Mapped[Decimal | None] = mapped_column(FixedDecimal(14, 2))
    currency: Mapped[str] = mapped_column(sa.String(3), nullable=False, default="GBP")
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
    )


class Task(Base):
    __tablename__ = "tasks"
    __table_args__ = (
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
        sa.CheckConstraint("max_turns >= 1", name="ck_tasks_max_turns"),
        sa.CheckConstraint("timeout_seconds >= 10", name="ck_tasks_timeout_seconds"),
        sa.CheckConstraint("retry_limit >= 0", name="ck_tasks_retry_limit"),
        sa.CheckConstraint("retry_count >= 0", name="ck_tasks_retry_count"),
    )

    id: Mapped[uuid.UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid.uuid4)
    business_id: Mapped[uuid.UUID] = mapped_column(
        sa.Uuid, sa.ForeignKey("businesses.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    product_id: Mapped[uuid.UUID | None] = mapped_column(sa.Uuid, index=True)
    title: Mapped[str] = mapped_column(sa.String(200), nullable=False)
    description: Mapped[str | None] = mapped_column(sa.Text)
    task_type: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    status: Mapped[str] = mapped_column(sa.String(32), nullable=False, default="queued", index=True)
    assigned_agent: Mapped[str | None] = mapped_column(sa.String(64))
    cost_limit_usd: Mapped[Decimal | None] = mapped_column(FixedDecimal(14, 2))
    max_turns: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=10)
    timeout_seconds: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=300)
    retry_limit: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=2)
    retry_count: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=0)
    # Milestone 8: lineage, dependency, priority and loop-prevention depth.
    parent_task_id: Mapped[uuid.UUID | None] = mapped_column(sa.Uuid, index=True)
    depends_on_task_id: Mapped[uuid.UUID | None] = mapped_column(sa.Uuid, index=True)
    priority: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=50, server_default="50", index=True
    )
    workflow_depth: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default="0"
    )
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
    )


class Approval(Base):
    __tablename__ = "approvals"
    __table_args__ = (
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

    id: Mapped[uuid.UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid.uuid4)
    business_id: Mapped[uuid.UUID] = mapped_column(
        sa.Uuid, sa.ForeignKey("businesses.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    task_id: Mapped[uuid.UUID | None] = mapped_column(sa.Uuid, index=True)
    action_type: Mapped[str] = mapped_column(sa.String(100), nullable=False)
    summary: Mapped[str] = mapped_column(sa.Text, nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONType, nullable=False, default=dict)
    status: Mapped[str] = mapped_column(
        sa.String(32), nullable=False, default="pending", index=True
    )
    requested_by: Mapped[str] = mapped_column(sa.String(255), nullable=False)
    decided_by: Mapped[str | None] = mapped_column(sa.String(255))
    decision_reason: Mapped[str | None] = mapped_column(sa.Text)
    decided_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    idempotency_key: Mapped[str | None] = mapped_column(sa.String(128))
    execution_status: Mapped[str] = mapped_column(
        sa.String(32), nullable=False, default="not_executed", server_default="not_executed"
    )
    executed_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    execution_result: Mapped[dict[str, Any] | None] = mapped_column(JSONType)
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now(), index=True
    )


class FinancialEntry(Base):
    """Actual revenue and expenses only. Never mix with estimated AI costs."""

    __tablename__ = "financial_entries"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ["product_id", "business_id"],
            ["products.id", "products.business_id"],
            name="fk_financial_entries_product_same_business",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            "entry_type IN ('revenue', 'expense')", name="ck_financial_entries_type"
        ),
        sa.CheckConstraint("length(currency) = 3", name="ck_financial_entries_currency_len"),
        sa.CheckConstraint(
            "source IN ('manual', 'import')", name="ck_financial_entries_source"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid.uuid4)
    business_id: Mapped[uuid.UUID] = mapped_column(
        sa.Uuid, sa.ForeignKey("businesses.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    product_id: Mapped[uuid.UUID | None] = mapped_column(sa.Uuid, index=True)
    entry_type: Mapped[str] = mapped_column(sa.String(16), nullable=False, index=True)
    amount: Mapped[Decimal] = mapped_column(FixedDecimal(14, 2), nullable=False)
    currency: Mapped[str] = mapped_column(sa.String(3), nullable=False, default="GBP")
    category: Mapped[str] = mapped_column(sa.String(100), nullable=False)
    description: Mapped[str | None] = mapped_column(sa.Text)
    occurred_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, index=True
    )
    source: Mapped[str] = mapped_column(sa.String(32), nullable=False, default="manual")
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
    )


class AIUsageCost(Base):
    """Estimated AI model usage costs only. Strictly separate from actual financials."""

    __tablename__ = "ai_usage_costs"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ["task_id", "business_id"],
            ["tasks.id", "tasks.business_id"],
            name="fk_ai_usage_costs_task_same_business",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint("input_tokens >= 0", name="ck_ai_usage_costs_input_tokens"),
        sa.CheckConstraint("output_tokens >= 0", name="ck_ai_usage_costs_output_tokens"),
    )

    id: Mapped[uuid.UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid.uuid4)
    business_id: Mapped[uuid.UUID] = mapped_column(
        sa.Uuid, sa.ForeignKey("businesses.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    task_id: Mapped[uuid.UUID | None] = mapped_column(sa.Uuid, index=True)
    provider: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    model: Mapped[str] = mapped_column(sa.String(128), nullable=False)
    input_tokens: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=0)
    output_tokens: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=0)
    estimated_cost_usd: Mapped[Decimal] = mapped_column(FixedDecimal(12, 6), nullable=False)
    trace_id: Mapped[str | None] = mapped_column(sa.String(255), index=True)
    recorded_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now(), index=True
    )


class AgentRun(Base):
    """Execution record for one bounded agent run on a task."""

    __tablename__ = "agent_runs"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ["task_id", "business_id"],
            ["tasks.id", "tasks.business_id"],
            name="fk_agent_runs_task_same_business",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            "agent_role IN ('portfolio_manager', 'research', 'product', 'marketing', "
            "'finance', 'growth')",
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
    )

    id: Mapped[uuid.UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid.uuid4)
    business_id: Mapped[uuid.UUID] = mapped_column(
        sa.Uuid, sa.ForeignKey("businesses.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    task_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid, nullable=False, index=True)
    agent_role: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    provider: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    model: Mapped[str] = mapped_column(sa.String(128), nullable=False)
    status: Mapped[str] = mapped_column(sa.String(32), nullable=False, default="running", index=True)
    turns_used: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=0)
    total_input_tokens: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=0)
    total_output_tokens: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=0)
    total_estimated_cost_usd: Mapped[Decimal] = mapped_column(
        FixedDecimal(12, 6), nullable=False, default=Decimal("0.000000")
    )
    output_summary: Mapped[str | None] = mapped_column(sa.Text)
    error_message: Mapped[str | None] = mapped_column(sa.Text)
    trace_id: Mapped[str | None] = mapped_column(sa.String(255), index=True)
    started_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now(), index=True
    )
    finished_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))


class Deliverable(Base):
    __tablename__ = "deliverables"
    __table_args__ = (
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

    id: Mapped[uuid.UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid.uuid4)
    business_id: Mapped[uuid.UUID] = mapped_column(
        sa.Uuid, sa.ForeignKey("businesses.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    originating_task_id: Mapped[uuid.UUID | None] = mapped_column(sa.Uuid, index=True)
    approval_id: Mapped[uuid.UUID | None] = mapped_column(sa.Uuid, index=True)
    generator_key: Mapped[str] = mapped_column(sa.String(64), nullable=False, index=True)
    variant: Mapped[str] = mapped_column(sa.String(32), nullable=False, default="standard")
    version: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=1)
    title: Mapped[str] = mapped_column(sa.String(200), nullable=False)
    file_name: Mapped[str] = mapped_column(sa.String(255), nullable=False)
    mime_type: Mapped[str] = mapped_column(sa.String(128), nullable=False)
    file_size_bytes: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    storage_path: Mapped[str] = mapped_column(sa.String(500), nullable=False)
    sha256_hex: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    validation_status: Mapped[str] = mapped_column(
        sa.String(32), nullable=False, default="passed"
    )
    validation_report: Mapped[dict[str, Any]] = mapped_column(
        JSONType, nullable=False, default=dict
    )
    approval_status: Mapped[str] = mapped_column(
        sa.String(32), nullable=False, default="pending_approval"
    )
    metadata_json: Mapped[dict[str, Any]] = mapped_column(
        JSONType, nullable=False, default=dict
    )
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now(), index=True
    )


class BusinessMemory(Base):
    """Business-scoped long-term memory written by agents (Milestone 8)."""

    __tablename__ = "business_memory"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ["source_task_id", "business_id"],
            ["tasks.id", "tasks.business_id"],
            name="fk_business_memory_task_same_business",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            "category IN ('research_finding', 'portfolio_decision', "
            "'product_decision', 'marketing_asset', 'owner_note', "
            "'finance_report', 'growth_proposal')",
            name="ck_business_memory_category",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid.uuid4)
    business_id: Mapped[uuid.UUID] = mapped_column(
        sa.Uuid, sa.ForeignKey("businesses.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    source_task_id: Mapped[uuid.UUID | None] = mapped_column(sa.Uuid, index=True)
    source_agent_role: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    category: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    title: Mapped[str] = mapped_column(sa.String(200), nullable=False)
    content: Mapped[str] = mapped_column(sa.Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now(), index=True
    )


class AuditLog(Base):
    __tablename__ = "audit_logs"
    __table_args__ = (
        sa.CheckConstraint(
            "actor_type IN ('owner', 'agent', 'system')", name="ck_audit_logs_actor_type"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid.uuid4)
    business_id: Mapped[uuid.UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("businesses.id", ondelete="RESTRICT"), index=True
    )
    actor_type: Mapped[str] = mapped_column(sa.String(32), nullable=False)
    actor_id: Mapped[str | None] = mapped_column(sa.String(255))
    event_type: Mapped[str] = mapped_column(sa.String(100), nullable=False, index=True)
    target_type: Mapped[str | None] = mapped_column(sa.String(100))
    target_id: Mapped[str | None] = mapped_column(sa.String(255))
    details: Mapped[dict[str, Any]] = mapped_column(JSONType, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now(), index=True
    )
