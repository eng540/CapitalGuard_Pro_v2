"""A6 (owner decision 2026-12-06): weekly awareness notice for PENDING recommendations that
never activated.

Notice only: the system NEVER changes a recommendation or its tracking on its own. Each analyst
with due PENDING recommendations gets ONE aggregated weekly notice listing them all, each with
exactly two actions — Cancel (#490 cancellation semantics, no market result) or Continue
monitoring (no change; the notice repeats next interval while any remain). Editing stays in the
control panel. The sweep is one indexed query on status=PENDING, read-only on
recommendation/tracking state; the only record written is a PENDING_REMINDER_SENT event per
listed recommendation so the cadence is known and never repeats early. No per-rec TTL state, no
migration.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

from capitalguard.config import settings
from capitalguard.infrastructure.db.base import SessionLocal
from capitalguard.infrastructure.db.models import (
    Recommendation, RecommendationEvent, RecommendationStatusEnum, User,
)

log = logging.getLogger(__name__)

CHECK_SECONDS = 3600.0
EVENT_TYPE = "PENDING_REMINDER_SENT"


def _utc(dt: Optional[datetime]) -> Optional[datetime]:
    return None if dt is None else (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc))


def due_pending_by_analyst(session: Session, now: datetime, interval: timedelta) -> Dict[int, List[Recommendation]]:
    """All PENDING recommendations grouped by analyst, for analysts with at least one rec whose
    last notice (or creation) is at least `interval` old. The listing includes every PENDING
    rec the analyst has that was not already noticed within this interval; due-ness only gates whether the weekly notice fires."""
    last_notice = (
        session.query(
            RecommendationEvent.recommendation_id.label("rid"),
            func.max(RecommendationEvent.event_timestamp).label("last"),
        )
        .filter(RecommendationEvent.event_type == EVENT_TYPE)
        .group_by(RecommendationEvent.recommendation_id)
        .subquery()
    )
    rows = (
        session.query(Recommendation, last_notice.c.last)
        .outerjoin(last_notice, last_notice.c.rid == Recommendation.id)
        .filter(Recommendation.status == RecommendationStatusEnum.PENDING)
        .order_by(Recommendation.created_at.asc())
        .all()
    )
    grouped: Dict[int, List[Recommendation]] = {}
    due_analysts = set()
    for rec, last in rows:
        anchor = _utc(last) or _utc(rec.created_at) or now
        if now - anchor >= interval:
            due_analysts.add(rec.analyst_id)
        if last is not None and now - _utc(last) < interval:
            # Already noticed within this interval (e.g. an earlier chunk of a partly delivered
            # sweep): a retry must not send it again. Never-noticed recs are always listed.
            continue
        grouped.setdefault(rec.analyst_id, []).append(rec)
    return {analyst_id: grouped[analyst_id] for analyst_id in due_analysts if analyst_id in grouped}


# Telegram limits: 4096 chars per message, 100 inline buttons. Each rec takes one row of two
# buttons, so cap a message at 45 recs (90 buttons) and split the text with headroom.
MAX_RECS_PER_MESSAGE = 45
MAX_TEXT_CHARS = 3900


def _rec_line(rec) -> str:
    since = _utc(rec.created_at)
    since_txt = since.strftime("%Y-%m-%d") if since else "unknown"
    return f"#{rec.id} {rec.asset} {rec.side} · entry {rec.entry} · pending since {since_txt}"


def chunk_recs(recs: List[Recommendation]) -> List[List[Recommendation]]:
    """Split a long pending list so every message stays inside Telegram's text/button limits."""
    chunks: List[List[Recommendation]] = []
    current: List[Recommendation] = []
    current_len = 0
    for rec in recs:
        line_len = len(_rec_line(rec)) + 1
        if current and (len(current) >= MAX_RECS_PER_MESSAGE or current_len + line_len > MAX_TEXT_CHARS):
            chunks.append(current)
            current, current_len = [], 0
        current.append(rec)
        current_len += line_len
    if current:
        chunks.append(current)
    return chunks


def reminder_text(recs: List[Recommendation], part: int = 1, parts: int = 1) -> str:
    header = f"⏰ Awareness notice: you have {len(recs)} pending recommendation(s) that never activated:"
    if parts > 1:
        header = f"⏰ Awareness notice (part {part}/{parts}): pending recommendations that never activated:"
    lines = [header]
    for rec in recs:
        lines.append(_rec_line(rec))
    lines.append(
        "For each: Cancel records no entry and no result; Continue monitoring keeps tracking. "
        "This notice repeats while any remain."
    )
    return "\n".join(lines)


async def run_pending_reminders(notifier, session: Optional[Session] = None, now: Optional[datetime] = None) -> int:
    """Send one aggregated notice per due analyst. Returns how many notices were sent.

    A failed send records nothing, so the next sweep retries instead of waiting a full interval.
    RetryAfter/flood handling is inherited from the notifier's _send_text."""
    from capitalguard.interfaces.telegram.keyboards import pending_reminder_keyboard

    now = now or datetime.now(timezone.utc)
    interval = timedelta(hours=settings.PENDING_REMINDER_INTERVAL_HOURS)
    own_session = session is None
    if own_session:
        session = SessionLocal()
    sent = 0
    try:
        for analyst_id, recs in due_pending_by_analyst(session, now, interval).items():
            analyst = session.get(User, analyst_id)
            chat_id = getattr(analyst, "telegram_user_id", None)
            if not chat_id:
                log.warning("pending reminder: no analyst chat for analyst_id=%s", analyst_id)
                continue
            chunks = chunk_recs(recs)
            delivered: List[Recommendation] = []
            for part, chunk in enumerate(chunks, start=1):
                result = await notifier.send_private_text(
                    chat_id,
                    reminder_text(chunk, part=part, parts=len(chunks)),
                    keyboard=pending_reminder_keyboard([rec.id for rec in chunk]),
                )
                if result is None:
                    # Nothing recorded for undelivered chunks, so the next sweep retries them.
                    log.warning("pending reminder send failed analyst=%s part=%s/%s; will retry next sweep", analyst_id, part, len(chunks))
                    break
                delivered.extend(chunk)
                # Stagger sends so the boot sweep does not burst every overdue analyst at once.
                await asyncio.sleep(0.5)
            if not delivered:
                continue
            for rec in delivered:
                session.add(RecommendationEvent(
                    recommendation_id=rec.id, event_type=EVENT_TYPE,
                    event_data={"asset": rec.asset, "side": rec.side},
                ))
            session.commit()
            sent += 1
            await asyncio.sleep(0.5)
        return sent
    finally:
        if own_session:
            session.close()


async def pending_reminder_loop(notifier) -> None:
    """Periodic sweep; follows the same pattern as the other background loops in main.py."""
    while True:
        try:
            sent = await run_pending_reminders(notifier)
            if sent:
                log.info("pending reminder sweep sent %s notice(s)", sent)
        except Exception:
            log.exception("pending reminder sweep failed")
        await asyncio.sleep(CHECK_SECONDS)
