"""Private historical channel audit API; no production trade or publishing commands."""
from __future__ import annotations

from fastapi import APIRouter, BackgroundTasks, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from capitalguard.application.services.channel_audit_scope import PublicChannelSource
from capitalguard.application.services.channel_audit_service import (
    ChannelAuditBusy, ChannelAuditNotFound, execute_public_audit, list_owned_audit_forwards,
    list_owned_public_audits, public_audit_status, read_owned_forward_audit, reserve_public_audit,
)
from capitalguard.infrastructure.db.uow import independent_read_session, independent_write_session
from .webapp import _require_workspace_actor, require_core_service_key, require_web_personal_reads

router = APIRouter(prefix="/api/webapp/historical/channel-audit", tags=["Historical channel audit"])


class AuditScopeLimits(BaseModel):
    model_config = ConfigDict(extra="forbid")
    max_posts: int = Field(gt=0)
    max_pages: int = Field(gt=0)
    read_budget_seconds: int = Field(gt=0)


class AuditStart(BaseModel):
    model_config = ConfigDict(extra="forbid")
    actor_telegram_id: int = Field(gt=0)
    link: str = Field(min_length=1, max_length=250)
    # The window the user was shown and confirmed. Absent only from an older
    # Web build, which promised the legacy window; Core caps it there.
    scope_limits: AuditScopeLimits | None = None


def _authenticate(request: Request, response: Response):
    require_core_service_key(request.headers.get("authorization"))
    response.headers["Cache-Control"] = "no-store"
    # Open to every workspace role by default; an owner restriction is
    # enforced (with its declared reason) in _require_workspace_actor.


@router.post("/public", status_code=202)
def start_public(command: AuditStart, request: Request, response: Response, background: BackgroundTasks):
    _authenticate(request, response)
    try:
        source = PublicChannelSource.from_input(command.link)
    except ValueError as exc:
        raise HTTPException(422, detail="CHANNEL_AUDIT_PUBLIC_LINK_REQUIRED") from exc
    try:
        with independent_write_session() as session:
            actor = _require_workspace_actor(session, command.actor_telegram_id, audit=True)
            audit_id = reserve_public_audit(
                session, actor_id=actor.id, source=source,
                agreed_limits=command.scope_limits.model_dump() if command.scope_limits else None).id
    except ChannelAuditBusy as exc:
        # Busy is a ValueError subclass: catch it first or cooldown/capacity
        # is misreported as an unconfirmed scope (receipt 837/838 defect).
        # Stage 7: the refusal names the declared limit and the wait in
        # Arabic, Retry-After carries the proven wait, and no reservation
        # was created — a refused start costs no AI reading.
        wait = exc.retry_after_seconds or 60  # Retry-After is always present (stage 9)
        limit_ar = {
            "CHANNEL_AUDIT_ACTIVE_LIMIT": "لديك تدقيق جارٍ بالفعل (حد تدقيق واحد نشط لكل حساب)",
            "CHANNEL_AUDIT_CAPACITY_LIMIT": "طابور التدقيق ممتلئ الآن (حد التزامن العام)",
            "CHANNEL_AUDIT_COOLDOWN": "فترة الانتظار بين التدقيقات لم تنته بعد",
            "CHANNEL_AUDIT_DAILY_LIMIT": "بلغت حد التدقيقات اليومي لحسابك",
        }.get(exc.reason, "التدقيق مشغول الآن")
        message_ar = limit_ar + (f". أعد المحاولة بعد {wait} ثانية." if wait else ". أعد المحاولة لاحقاً.")
        headers = {"Retry-After": str(wait)}
        raise HTTPException(429, headers=headers, detail={
            "code": exc.reason, "message_ar": message_ar,
            "retry_after_seconds": wait, "reading_consumed": False}) from exc
    except ValueError as exc:
        raise HTTPException(422, detail="CHANNEL_AUDIT_SCOPE_NOT_CONFIRMED") from exc
    background.add_task(execute_public_audit, audit_id)
    return {"id": audit_id}


@router.get("/public")
def read_public(actor_telegram_id: int, request: Request, response: Response, audit_id: int | None = None):
    _authenticate(request, response)
    try:
        with independent_read_session() as session:
            require_web_personal_reads(session, actor_telegram_id)
            actor = _require_workspace_actor(session, actor_telegram_id, audit=True)
            return {"audit": public_audit_status(session, actor_id=actor.id, audit_id=audit_id)}
    except ChannelAuditNotFound as exc:
        raise HTTPException(404, detail="CHANNEL_AUDIT_NOT_FOUND") from exc


@router.get("/public/history")
def read_public_history(actor_telegram_id: int, request: Request, response: Response,
                        before_id: int | None = Query(default=None, gt=0, le=2_147_483_647)):
    _authenticate(request, response)
    with independent_read_session() as session:
        require_web_personal_reads(session, actor_telegram_id)
        actor = _require_workspace_actor(session, actor_telegram_id, audit=True)
        return list_owned_public_audits(session, actor_id=actor.id, before_id=before_id)


@router.get("/forward")
def read_forwards(actor_telegram_id: int, request: Request, response: Response, receipt_id: int | None = None):
    _authenticate(request, response)
    try:
        with independent_read_session() as session:
            require_web_personal_reads(session, actor_telegram_id)
            actor = _require_workspace_actor(session, actor_telegram_id, audit=True)
            if receipt_id is None:
                return {"forwards": list_owned_audit_forwards(session, actor_id=actor.id)}
            return {"forward": read_owned_forward_audit(session, actor_id=actor.id, receipt_id=receipt_id)}
    except ChannelAuditNotFound as exc:
        raise HTTPException(404, detail="CHANNEL_AUDIT_FORWARD_NOT_FOUND") from exc
