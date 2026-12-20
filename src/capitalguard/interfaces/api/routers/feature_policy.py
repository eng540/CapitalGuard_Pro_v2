"""Web surface availability. Only the current active Core owner may change it."""
from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from capitalguard.application.services.channel_audit_service import ChannelAuditBusy, lock_public_audit_capacity
from capitalguard.application.services.feature_policy import (
    CustomerFeature, PolicyRevisionChanged, read_feature_policy, set_feature_policy,
)
from capitalguard.application.services.web_command_service import WebCommandError, WebCommandService
from capitalguard.infrastructure.db.uow import independent_read_session, independent_write_session
from .webapp import _require_workspace_actor, require_core_service_key

router = APIRouter(prefix="/api/webapp", tags=["Customer feature policy"])
_NO_STORE = {"Cache-Control": "private, no-store"}


class FeaturePolicyCommand(BaseModel):
    model_config = ConfigDict(extra="forbid")
    actor_telegram_id: int = Field(strict=True, gt=0, le=2**53 - 1)
    feature: CustomerFeature
    enabled: bool = Field(strict=True)
    reason: str | None = Field(default=None, max_length=240)
    expected_revision: int = Field(strict=True, ge=0, le=2**31 - 2)


def _auth(request: Request, response: Response):
    require_core_service_key(request.headers.get("authorization"))
    response.headers.update(_NO_STORE)


def _owner(session, actor_telegram_id: int):
    try:
        return WebCommandService().require_active_owner(session, actor_telegram_id)
    except WebCommandError as exc:
        raise HTTPException(403, detail="FEATURE_POLICY_OWNER_REQUIRED", headers=_NO_STORE) from exc


@router.get("/feature-availability")
def read_availability(actor_telegram_id: int, request: Request, response: Response):
    _auth(request, response)
    with independent_read_session() as session:
        _require_workspace_actor(session, actor_telegram_id)
        # Owner notes must not be sent to regular accounts.
        return {feature.value: read_feature_policy(session, feature)["enabled"] for feature in CustomerFeature}


@router.get("/owner/feature-policy")
def read_owner_policy(actor_telegram_id: int, request: Request, response: Response):
    _auth(request, response)
    with independent_read_session() as session:
        _owner(session, actor_telegram_id)
        return {"policies": [read_feature_policy(session, feature) for feature in CustomerFeature]}


@router.post("/owner/feature-policy")
def update_owner_policy(command: FeaturePolicyCommand, request: Request, response: Response):
    _auth(request, response)
    try:
        with independent_write_session() as session:
            owner = _owner(session, command.actor_telegram_id)
            if command.feature is CustomerFeature.CHANNEL_AUDIT and session.get_bind().dialect.name == "postgresql":
                # Serialize with reservation/reconciliation. Work admitted before a close can finish.
                lock_public_audit_capacity(session)
            return set_feature_policy(session, command.feature, enabled=command.enabled, reason=command.reason,
                                      expected_revision=command.expected_revision, owner_id=owner.id)
    except PolicyRevisionChanged as exc:
        raise HTTPException(409, detail="FEATURE_POLICY_CHANGED", headers=_NO_STORE) from exc
    except ChannelAuditBusy as exc:
        raise HTTPException(409, detail="FEATURE_POLICY_BUSY", headers=_NO_STORE) from exc
    except ValueError as exc:
        raise HTTPException(422, detail="FEATURE_POLICY_INVALID", headers=_NO_STORE) from exc
