"""Owner-only Deliverables endpoints (generator registry, list, generate, download)."""

from datetime import datetime
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import Response

from app.integrations.storage import StorageError
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.api.deps import get_app_settings, get_db
from app.auth.owner import Owner, require_owner
from app.auth.permissions import (
    BusinessContext,
    require_business_access,
    require_operational_business,
)
from app.config import Settings
from app.db.models import Deliverable
from app.db.scope import business_scope
from app.deliverables.common import DeliverableSpecError
from app.deliverables.registry import UnknownGeneratorError, get_default_registry
from app.deliverables.service import (
    generate_and_store_deliverables,
    read_deliverable_bytes,
)

router = APIRouter(tags=["deliverables"])


class GeneratorInfoResponse(BaseModel):
    key: str
    label: str
    description: str


class DeliverableResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    business_id: UUID
    originating_task_id: UUID | None
    approval_id: UUID | None
    generator_key: str
    variant: str
    version: int
    title: str
    file_name: str
    mime_type: str
    file_size_bytes: int
    sha256_hex: str
    validation_status: str
    validation_report: dict[str, Any]
    approval_status: str
    metadata_json: dict[str, Any]
    created_at: datetime


class GenerateDeliverableRequest(BaseModel):
    generator_key: str = Field(..., min_length=1, max_length=64)
    title: str = Field(..., min_length=2, max_length=160)
    context: dict[str, Any] = Field(default_factory=dict)


@router.get("/deliverables/generators", response_model=list[GeneratorInfoResponse])
def list_deliverable_generators(
    _owner: Owner = Depends(require_owner),
) -> list[GeneratorInfoResponse]:
    return [
        GeneratorInfoResponse(**g) for g in get_default_registry().list_generators()
    ]


@router.get(
    "/businesses/{business_id}/deliverables",
    response_model=list[DeliverableResponse],
)
def list_business_deliverables(
    ctx: BusinessContext = Depends(require_business_access),
    db: Session = Depends(get_db),
) -> list[DeliverableResponse]:
    with business_scope(db, ctx.business_id) as scoped:
        rows = list(
            db.execute(
                scoped.select(Deliverable).order_by(Deliverable.created_at.desc())
            )
            .scalars()
            .all()
        )
    return [DeliverableResponse.model_validate(r) for r in rows]


@router.post(
    "/businesses/{business_id}/deliverables/generate",
    response_model=list[DeliverableResponse],
    status_code=status.HTTP_201_CREATED,
)
def manual_generate_deliverables(
    body: GenerateDeliverableRequest,
    ctx: BusinessContext = Depends(require_operational_business),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> list[DeliverableResponse]:
    try:
        rows = generate_and_store_deliverables(
            db,
            settings,
            business_id=ctx.business_id,
            generator_key=body.generator_key,
            context={"title": body.title, **body.context},
            approval_status="draft",
            actor_type="owner",
            actor_id=str(ctx.owner.user_id),
        )
    except UnknownGeneratorError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc
    except DeliverableSpecError as exc:
        raise HTTPException(
            status_code=422, detail=str(exc)
        ) from exc
    return [DeliverableResponse.model_validate(r) for r in rows]


@router.get("/businesses/{business_id}/deliverables/{deliverable_id}/download")
def download_deliverable(
    deliverable_id: UUID,
    ctx: BusinessContext = Depends(require_business_access),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> Response:
    with business_scope(db, ctx.business_id) as scoped:
        row = scoped.get(Deliverable, deliverable_id)
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Deliverable not found."
        )
    try:
        data = read_deliverable_bytes(settings, row)
    except StorageError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Deliverable file is missing from storage.",
        ) from None
    return Response(
        content=data,
        media_type=row.mime_type,
        headers={"Content-Disposition": f'attachment; filename="{row.file_name}"'},
    )
