"""Deliverables storage, versioning, QA validation, and audit logging service."""

from datetime import datetime, timezone
import hashlib
from pathlib import Path
from typing import Any
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import Settings
from app.db.models import AuditLog, Deliverable
from app.db.scope import business_scope
from app.integrations.storage import get_storage
from app.deliverables.registry import (
    DeliverableGeneratorRegistry,
    get_default_registry,
)


def resolve_deliverable_path(settings: Settings, deliverable: Deliverable) -> Path:
    """Local-disk path of a deliverable (LocalStorage only)."""
    root = Path(settings.deliverables_storage_dir).resolve()
    candidate = (root / deliverable.storage_path).resolve()
    if not candidate.is_relative_to(root):
        raise ValueError("Deliverable path escapes storage root.")
    return candidate


def read_deliverable_bytes(settings: Settings, deliverable: Deliverable) -> bytes:
    """Read a deliverable's file from the configured storage backend."""
    return get_storage(settings).get(deliverable.storage_path)


def generate_and_store_deliverables(
    session: Session,
    settings: Settings,
    *,
    business_id: UUID,
    generator_key: str,
    context: dict[str, Any],
    originating_task_id: UUID | None = None,
    approval_id: UUID | None = None,
    approval_status: str = "pending_approval",
    actor_type: str = "owner",
    actor_id: str | None = None,
    registry: DeliverableGeneratorRegistry | None = None,
) -> list[Deliverable]:
    """Generate, validate, version, store, and audit all files produced by a generator."""
    active_registry = registry or get_default_registry()
    generator = active_registry.get(generator_key)
    generated_files = generator.generate(context)

    storage = get_storage(settings)
    now = datetime.now(timezone.utc)
    created_rows: list[Deliverable] = []

    with business_scope(session, business_id) as scoped:
        for gf in generated_files:
            report = generator.validate(gf)
            val_status = "passed" if report.get("passed") else "failed"

            max_ver = session.execute(
                select(func.coalesce(func.max(Deliverable.version), 0)).where(
                    Deliverable.business_id == business_id,
                    Deliverable.generator_key == generator_key,
                    Deliverable.variant == gf.variant,
                )
            ).scalar_one()
            next_version = int(max_ver) + 1

            versioned_name = f"v{next_version}_{gf.file_name}"
            rel_path = f"{business_id}/{versioned_name}"
            storage.put(rel_path, gf.content_bytes, gf.mime_type)
            sha256_hex = hashlib.sha256(gf.content_bytes).hexdigest()

            row = Deliverable(
                business_id=business_id,
                originating_task_id=originating_task_id,
                approval_id=approval_id,
                generator_key=generator_key,
                variant=gf.variant,
                version=next_version,
                title=gf.title,
                file_name=versioned_name,
                mime_type=gf.mime_type,
                file_size_bytes=len(gf.content_bytes),
                storage_path=rel_path,
                sha256_hex=sha256_hex,
                validation_status=val_status,
                validation_report=report,
                approval_status=approval_status,
                metadata_json=gf.metadata,
                created_at=now,
            )
            scoped.add(row)
            session.flush()

            scoped.add(
                AuditLog(
                    business_id=business_id,
                    actor_type=actor_type,
                    actor_id=actor_id,
                    event_type="deliverable.created",
                    target_type="deliverable",
                    target_id=str(row.id),
                    details={
                        "generator_key": generator_key,
                        "variant": gf.variant,
                        "version": next_version,
                        "file_name": versioned_name,
                        "validation_status": val_status,
                        "originating_task_id": str(originating_task_id)
                        if originating_task_id
                        else None,
                    },
                    created_at=now,
                )
            )
            created_rows.append(row)

        session.commit()
    # The scope is transaction-local, so re-enter it after the commit; otherwise
    # a NOBYPASSRLS role (production) cannot see the rows it just wrote.
    with business_scope(session, business_id):
        for r in created_rows:
            session.refresh(r)
    return created_rows
