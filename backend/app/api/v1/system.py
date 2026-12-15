"""Owner-only global emergency stop endpoints."""

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict, StringConstraints
from sqlalchemy.orm import Session

from app.api.deps import get_app_settings, get_db
from app.auth.owner import Owner, require_owner
from app.config import Settings
from app.services import emergency_stop
from app.services.emergency_stop import EmergencyStopStatus, SystemStateMissingError

router = APIRouter(prefix="/system", tags=["system"])

Reason = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=10, max_length=1000)
]


class EmergencyStopChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: Reason


class EmergencyStopResponse(BaseModel):
    active: bool
    reason: str | None
    updated_by: str | None
    updated_at: datetime | None
    agent_execution_enabled: bool
    external_actions_enabled: bool


def _response(state: EmergencyStopStatus, settings: Settings) -> EmergencyStopResponse:
    return EmergencyStopResponse(
        active=state.active,
        reason=state.reason,
        updated_by=state.updated_by,
        updated_at=state.updated_at,
        agent_execution_enabled=settings.agent_execution_enabled,
        external_actions_enabled=settings.external_actions_enabled,
    )


def _state_missing() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="System state is missing. Run database migrations.",
    )


@router.get("/emergency-stop", response_model=EmergencyStopResponse)
def get_emergency_stop(
    _owner: Owner = Depends(require_owner),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> EmergencyStopResponse:
    return _response(emergency_stop.get_status(db), settings)


@router.post("/emergency-stop/activate", response_model=EmergencyStopResponse)
def activate_emergency_stop(
    body: EmergencyStopChange,
    owner: Owner = Depends(require_owner),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> EmergencyStopResponse:
    try:
        state = emergency_stop.activate(db, owner_id=owner.user_id, reason=body.reason)
    except SystemStateMissingError:
        raise _state_missing() from None
    return _response(state, settings)


@router.post("/emergency-stop/clear", response_model=EmergencyStopResponse)
def clear_emergency_stop(
    body: EmergencyStopChange,
    owner: Owner = Depends(require_owner),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> EmergencyStopResponse:
    try:
        state = emergency_stop.clear(db, owner_id=owner.user_id, reason=body.reason)
    except SystemStateMissingError:
        raise _state_missing() from None
    return _response(state, settings)
