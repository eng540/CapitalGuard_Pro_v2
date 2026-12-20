"""Private historical channel audit API; no production trade or publishing commands."""
from __future__ import annotations

from fastapi import APIRouter, BackgroundTasks, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from capitalguard.application.services.channel_audit_scope import PublicChannelSource
from capitalguard.application.services.feature_policy import CustomerFeature, FeatureRestricted, feature_open
from capitalguard.application.services.channel_audit_service import (
    ChannelAuditBusy, ChannelAuditNotFound, execute_public_audit, list_owned_audit_forwards,
    list_owned_public_audits, public_audit_status, read_owned_forward_audit, reserve_public_audit,
)
from capitalguard.infrastructure.db.uow import independent_read_session, independent_write_session
from .webapp import _require_workspace_actor, require_core_service_key, require_web_personal_reads

router = APIRouter(prefix="/api/webapp/historical/channel-audit", tags=["Historical channel audit"])


class AuditStart(BaseModel):
    model_config = ConfigDict(extra="forbid")
    actor_telegram_id: int = Field(gt=0)
    link: str = Field(min_length=1, max_length=250)


def _authenticate(request: Request, response: Response):
    require_core_service_key(request.headers.get("authorization"))
    response.headers["Cache-Control"] = "no-store"


def _restricted():
    return HTTPException(403, detail="FEATURE_RESTRICTED_BY_OWNER", headers={"Cache-Control": "no-store"})


def _require_audit_reads(session):
    if not feature_open(session, CustomerFeature.CHANNEL_AUDIT):
        raise _restricted()


@router.post("/public", status_code=202)
def start_public(command: AuditStart, request: Request, response: Response, background: BackgroundTasks):
    _authenticate(request, response)
    try:
        source = PublicChannelSource.from_input(command.link)
    except ValueError as exc:
        raise HTTPException(422, detail="CHANNEL_AUDIT_PUBLIC_LINK_REQUIRED") from exc
    try:
        with independent_write_session() as session:
            actor = _require_workspace_actor(session, command.actor_telegram_id)
            audit_id = reserve_public_audit(session, actor_id=actor.id, source=source).id
    except FeatureRestricted as exc:
        raise _restricted() from exc
    except ChannelAuditBusy as exc:
        raise HTTPException(429, detail="CHANNEL_AUDIT_BUSY") from exc
    background.add_task(execute_public_audit, audit_id)
    return {"id": audit_id}


@router.get("/public")
def read_public(actor_telegram_id: int, request: Request, response: Response, audit_id: int | None = None):
    _authenticate(request, response)
    require_web_personal_reads()
    try:
        with independent_read_session() as session:
            actor = _require_workspace_actor(session, actor_telegram_id)
            _require_audit_reads(session)
            return {"audit": public_audit_status(session, actor_id=actor.id, audit_id=audit_id)}
    except ChannelAuditNotFound as exc:
        raise HTTPException(404, detail="CHANNEL_AUDIT_NOT_FOUND") from exc


@router.get("/public/history")
def read_public_history(actor_telegram_id: int, request: Request, response: Response,
                        before_id: int | None = Query(default=None, gt=0, le=2_147_483_647)):
    _authenticate(request, response)
    require_web_personal_reads()
    with independent_read_session() as session:
        actor = _require_workspace_actor(session, actor_telegram_id)
        _require_audit_reads(session)
        return list_owned_public_audits(session, actor_id=actor.id, before_id=before_id)


@router.get("/forward")
def read_forwards(actor_telegram_id: int, request: Request, response: Response, receipt_id: int | None = None):
    _authenticate(request, response)
    require_web_personal_reads()
    try:
        with independent_read_session() as session:
            actor = _require_workspace_actor(session, actor_telegram_id)
            _require_audit_reads(session)
            if receipt_id is None:
                return {"forwards": list_owned_audit_forwards(session, actor_id=actor.id)}
            return {"forward": read_owned_forward_audit(session, actor_id=actor.id, receipt_id=receipt_id)}
    except ChannelAuditNotFound as exc:
        raise HTTPException(404, detail="CHANNEL_AUDIT_FORWARD_NOT_FOUND") from exc
