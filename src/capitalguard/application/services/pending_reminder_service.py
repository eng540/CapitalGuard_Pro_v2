"""A6 (owner decision 2026-12-06): weekly awareness notice for PENDING recommendations that
never activated.

Notice only: the system NEVER changes a recommendation or its tracking on its own. The analyst
gets exactly two actions on the notice — Cancel (#490 cancellation semantics, no market result)
or Continue monitoring (no change; the notice repeats next interval). Editing stays in the
control panel. The sweep is read-only on recommendation/tracking state; the only record written
is a PENDING_REMINDER_SENT event so the cadence is known and never repeats early.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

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


def due_pending_recommendations(session: Session, now: datetime, interval: timedelta) -> list:
    """PENDING recommendations whose last notice (or creation) is at least `interval` old."""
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
        .all()
    )
    due = []
    for rec, last in rows:
        anchor = _utc(last) or _utc(rec.created_at) or now
        if now - anchor >= interval:
            due.append(rec)
    return due


def reminder_text(rec: Recommendation) -> str:
    since = _utc(rec.created_at)
    since_txt = since.strftime("%Y-%m-%d %H:%M UTC") if since else "unknown"
    return (
        f"⏰ Awareness notice: recommendation #{rec.id} ({rec.asset} {rec.side}) has been pending since "
        f"{since_txt} and never activated.\n"
        "Choose Cancel to cancel it (no entry or result is recorded), or Continue monitoring. "
        "This notice repeats until you act."
    )


async def run_pending_reminders(notifier, session: Optional[Session] = None, now: Optional[datetime] = None) -> int:
    """Send one notice per due PENDING recommendation. Returns how many notices were sent.

    A failed send records nothing, so the next sweep retries instead of waiting a full interval."""
    from capitalguard.interfaces.telegram.keyboards import pending_reminder_keyboard

    now = now or datetime.now(timezone.utc)
    interval = timedelta(hours=settings.PENDING_REMINDER_INTERVAL_HOURS)
    own_session = session is None
    if own_session:
        session = SessionLocal()
    sent = 0
    try:
        for rec in due_pending_recommendations(session, now, interval):
            analyst = session.get(User, rec.analyst_id)
            chat_id = getattr(analyst, "telegram_user_id", None)
            if not chat_id:
                log.warning("pending reminder: no analyst chat for rec %s", rec.id)
                continue
            result = await notifier.send_private_text(
                chat_id, reminder_text(rec), keyboard=pending_reminder_keyboard(rec.id)
            )
            if result is None:
                log.warning("pending reminder send failed rec=%s; will retry next sweep", rec.id)
                continue
            session.add(RecommendationEvent(
                recommendation_id=rec.id, event_type=EVENT_TYPE,
                event_data={"asset": rec.asset, "side": rec.side},
            ))
            session.commit()
            sent += 1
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
