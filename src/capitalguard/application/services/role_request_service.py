"""Role requests: a user asks for analyst access in the bot, the admin decides with one tap.

Pure database rules, no Telegram. The caller owns commit/rollback. Every refusal is a stable outcome string, never an
exception, so a double tap or a stranger's tap is a normal, logged no-op."""
from __future__ import annotations

import html
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select

from capitalguard.domain.entities import UserType
from capitalguard.infrastructure.db.models import RoleRequest, User

log = logging.getLogger(__name__)

COOLDOWN_AFTER_REJECT = timedelta(days=7)
MAX_REQUESTS_PER_USER = 3
NOTE_MAX = 200
ROLE = "ANALYST"  # v1: only analyst is requestable; ADMIN never is

# outcomes
CREATED, PENDING, COOLDOWN, LIMIT, ALREADY_ANALYST = "CREATED", "PENDING", "COOLDOWN", "LIMIT", "ALREADY_ANALYST"
APPROVED, REJECTED, CANCELED = "APPROVED", "REJECTED", "CANCELED"
UNAUTHORIZED, NOT_FOUND, ALREADY_DECIDED, SELF_DECISION, NOTHING_PENDING = (
    "UNAUTHORIZED", "NOT_FOUND", "ALREADY_DECIDED", "SELF_DECISION", "NOTHING_PENDING")


def clean_note(note: str | None) -> str | None:
    text = " ".join(str(note or "").split())[:NOTE_MAX]
    return text or None


def _is_analyst(user: User) -> bool:
    value = getattr(user.user_type, "value", user.user_type)
    return str(value).upper() in {"ANALYST", "ADMIN"}


def _utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def pending_for(session, user: User) -> RoleRequest | None:
    return session.execute(
        select(RoleRequest).where(RoleRequest.user_id == user.id, RoleRequest.status == "PENDING")
    ).scalars().first()


def create_request(session, user: User, *, note: str | None = None, now: datetime | None = None):
    """Returns (outcome, row_or_None). Never creates a second pending row."""
    now = now or datetime.now(timezone.utc)
    if _is_analyst(user):
        return ALREADY_ANALYST, None
    existing = pending_for(session, user)
    if existing is not None:
        return PENDING, existing
    total = session.execute(select(func.count(RoleRequest.id)).where(RoleRequest.user_id == user.id)).scalar_one()
    if total >= MAX_REQUESTS_PER_USER:
        return LIMIT, None
    last_rejected = session.execute(
        select(RoleRequest).where(RoleRequest.user_id == user.id, RoleRequest.status == "REJECTED")
        .order_by(RoleRequest.decided_at.desc())
    ).scalars().first()
    if last_rejected is not None and last_rejected.decided_at is not None:
        if now - _utc(last_rejected.decided_at) < COOLDOWN_AFTER_REJECT:
            return COOLDOWN, last_rejected
    row = RoleRequest(user_id=user.id, requested_role=ROLE, status="PENDING", note=clean_note(note))
    session.add(row)
    session.flush()
    log.info("Role request created: request_id=%s user_id=%s role=%s", row.id, user.id, ROLE)
    return CREATED, row


def cancel_request(session, user: User, *, now: datetime | None = None):
    row = pending_for(session, user)
    if row is None:
        return NOTHING_PENDING, None
    row.status = "CANCELED"
    row.decided_at = now or datetime.now(timezone.utc)
    session.flush()
    log.info("Role request canceled by requester: request_id=%s user_id=%s", row.id, user.id)
    return CANCELED, row


def decide(session, *, request_id: int, decider_telegram_id: int, admin_telegram_id, approve: bool,
           now: datetime | None = None):
    """The admin check is made here, not only by the button. Returns (outcome, row_or_None, requester_or_None)."""
    if not admin_telegram_id or str(decider_telegram_id) != str(admin_telegram_id):
        log.warning("Role request decision refused: request_id=%s decider=%s reason=not_admin", request_id, decider_telegram_id)
        return UNAUTHORIZED, None, None
    row = session.get(RoleRequest, int(request_id))
    if row is None:
        return NOT_FOUND, None, None
    requester = session.get(User, row.user_id)
    if row.status != "PENDING":
        return ALREADY_DECIDED, row, requester
    if requester is not None and str(requester.telegram_user_id) == str(decider_telegram_id):
        log.warning("Role request decision refused: request_id=%s reason=self_decision", row.id)
        return SELF_DECISION, row, requester
    row.status = "APPROVED" if approve else "REJECTED"
    row.decided_at = now or datetime.now(timezone.utc)
    row.decided_by_telegram_id = int(decider_telegram_id)
    if approve and requester is not None:
        requester.user_type = UserType.ANALYST  # the role comes from the row (ANALYST only in v1), never from callback data
    session.flush()
    log.info("Role request decided: request_id=%s user_id=%s outcome=%s by=%s", row.id, row.user_id, row.status, decider_telegram_id)
    return row.status, row, requester


def admin_notice_text(row: RoleRequest, user: User) -> str:
    name = html.escape(str(user.first_name or "—"))
    handle = f"@{html.escape(str(user.username))}" if user.username else "—"
    joined = _utc(user.created_at).strftime("%Y-%m-%d") if user.created_at else "—"
    lines = [
        "<b>طلب صلاحية محلل</b>",
        f"الاسم: {name}",
        f"المعرّف: {handle}",
        f"الرقم: <code>{int(user.telegram_user_id)}</code>",
        f"تاريخ الانضمام: {joined}",
    ]
    if row.note:
        lines.append(f"السبب: {html.escape(row.note)}")
    return "\n".join(lines)
