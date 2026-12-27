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

from capitalguard.domain.native_spot_paper import PAPER_REVISION_PREFIX
from sqlalchemy import func
from sqlalchemy.orm import Session, noload

from capitalguard.application.display_presentation import (
    arabic_status_label, direction_label_ar, display_ref_or_unavailable,
)
from capitalguard.config import settings
from capitalguard.infrastructure.db.base import SessionLocal
from capitalguard.infrastructure.db.models import (
    Recommendation, RecommendationEvent, RecommendationStatusEnum, User, UserTrade, UserTradeEvent, UserTradeStatusEnum,
)

log = logging.getLogger(__name__)

CHECK_SECONDS = 3600.0
EVENT_TYPE = "PENDING_REMINDER_SENT"

# Weekly awareness notice for TRACKED rows (owner 86489571, replacing the deleted automatic endings):
# a WATCH item older than the removed 30-day line, or a personal trade that never activated past the removed
# 7-day line, is NEVER ended by the system — its owner gets one aggregated weekly notice (Cancel / Continue,
# A6-style). Waffar's reading (the row owner is the only reachable party) is an applied interpretation declared
# in the policy PR, not a recorded owner decision.
TRACKED_EVENT_TYPE = "TRACKED_REMINDER_SENT"
WATCH_LINGER_AGE = timedelta(days=30)
PERSONAL_PENDING_LINGER_AGE = timedelta(days=7)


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
        session.query(Recommendation, last_notice.c.last).options(noload(Recommendation.events))
        .outerjoin(last_notice, last_notice.c.rid == Recommendation.id)
        .filter(Recommendation.status == RecommendationStatusEnum.PENDING,
                Recommendation.native_acceptance_revision.is_(None)
                | ~Recommendation.native_acceptance_revision.startswith(PAPER_REVISION_PREFIX))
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


def _side_label(side) -> str:
    return direction_label_ar(side)


def _rec_line(rec) -> str:
    since = _utc(rec.created_at)
    since_txt = since.strftime("%Y-%m-%d") if since else "غير متاح"
    ref = display_ref_or_unavailable(getattr(rec, "public_ref", None))
    return f"{ref} · {rec.asset} {_side_label(rec.side)} · الدخول {rec.entry} · بانتظار التفعيل منذ {since_txt}"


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
    header = f"⏰ تنبيه: لديك {len(recs)} توصية بانتظار التفعيل لم تتفعّل بعد:"
    if parts > 1:
        header = f"⏰ تنبيه (الجزء {part}/{parts}): توصيات بانتظار التفعيل لم تتفعّل بعد:"
    lines = [header]
    for rec in recs:
        lines.append(_rec_line(rec))
    lines.append(
        "لكل توصية: الإلغاء لا يسجّل دخولاً ولا نتيجة؛ ومتابعة المراقبة تُبقي التتبع. "
        "يتكرر هذا التنبيه ما دامت أي توصية باقية."
    )
    return "\n".join(lines)


def expire_due_pending(session: Session, now: datetime, notifier=None) -> int:
    """Apply analyst-set validity: a PENDING rec past ``valid_until`` expires.

    No validity set = valid until the analyst cancels (never expired here).
    Expiry is a recorded pre-entry end (EXPIRED event, no entry, no result);
    the channel card update and one-line reply go through the durable outbox.
    """
    due = (session.query(Recommendation).options(noload(Recommendation.events))
           .filter(Recommendation.status == RecommendationStatusEnum.PENDING,
                   Recommendation.valid_until.isnot(None),
                   Recommendation.valid_until <= now)
           .all())
    if not due:
        return 0
    from capitalguard.infrastructure.db.models import PublishedMessage
    from capitalguard.interfaces.formatting.channel_lifecycle import event_line
    outbox = None
    if notifier is not None:
        try:
            from capitalguard.application.services.publication_outbox_service import PublicationOutboxService
            from capitalguard.infrastructure.db.repository import RecommendationRepository
            outbox = PublicationOutboxService(RecommendationRepository(), notifier)
        except Exception:
            log.exception("pending expiry: outbox unavailable")
    expired = 0
    for rec in due:
        # Locked recheck in the single status writer: a rec activated
        # before validity keeps its state.
        from capitalguard.application.services.lifecycle_service import LifecycleService
        if not LifecycleService.expire_pending_locked(session, rec.id, now):
            continue
        expired += 1
        session.add(RecommendationEvent(
            recommendation_id=rec.id, event_type="EXPIRED",
            event_data={"valid_until": _utc(rec.valid_until).isoformat()}))
        # Production sessions do not autoflush: make the EXPIRED event
        # visible to the outbox enqueue query in this same transaction.
        session.flush()
        if outbox is not None:
            analyst = session.get(User, rec.analyst_id)
            if analyst is not None and type(analyst.telegram_user_id) is int and analyst.telegram_user_id > 0:
                outbox.enqueue_operation(
                    session, rec.id, [analyst.telegram_user_id], "FOLLOWER_NOTICE",
                    f"analyst:expired:{rec.id}",
                    payload={"text": f"📩 توصيتك #{rec.asset} {rec.side} — انتهت صلاحية التوصية دون دخول · لا نتيجة",
                             "supersede_scope": f"analyst:{rec.id}"})
            channels = [m.telegram_channel_id for m in session.query(PublishedMessage)
                        .filter_by(recommendation_id=rec.id).all()]
            if channels:
                outbox.enqueue_operation(
                    session, rec.id, channels, "REPLY", f"expired:{rec.id}",
                    payload={"text": event_line('⌛', rec.asset, rec.side,
                                                'انتهت صلاحية التوصية دون دخول · لا نتيجة')})
                outbox.enqueue_operation(
                    session, rec.id, channels, "UPDATE", f"expired-card:{rec.id}")
    session.commit()
    return expired


WATCH_EXPIRY_WARNING_DAYS = 3
EXPIRY_WARNING_EVENT = "WATCH_EXPIRY_WARNING_SENT"


def warn_watch_expiring(session, now, notifier=None) -> int:
    """One private warning three days before a WATCH item's real expiry.

    A WATCH item never ends by age (owner ruling); the only dated expiry
    it can inherit is its source recommendation's analyst-set validity.
    Items without one have no expiry to warn about and stay on the weekly
    aggregated reminder. The warning is durable (same box), once per
    validity date, with values and the next step."""
    if notifier is None:
        return 0
    from capitalguard.application.services.publication_outbox_service import PublicationOutboxService
    from capitalguard.infrastructure.db.repository import RecommendationRepository
    horizon = now + timedelta(days=WATCH_EXPIRY_WARNING_DAYS)
    rows = (session.query(UserTrade, Recommendation).options(noload(UserTrade.events), noload(Recommendation.events))
            .join(Recommendation, Recommendation.id == UserTrade.source_recommendation_id)
            .filter(UserTrade.tracking_kind == "WATCH",
                    UserTrade.status == UserTradeStatusEnum.WATCHLIST,
                    Recommendation.valid_until.isnot(None),
                    Recommendation.valid_until > now,
                    Recommendation.valid_until <= horizon)
            .all())
    if not rows:
        return 0
    outbox = PublicationOutboxService(RecommendationRepository(), notifier)
    warned = 0
    for trade, source in rows:
        valid_until = _utc(source.valid_until)
        already = session.query(UserTradeEvent.id).filter_by(
            user_trade_id=trade.id, event_type=EXPIRY_WARNING_EVENT).all()
        if any((session.get(UserTradeEvent, row[0]).event_data or {}).get('valid_until')
               == valid_until.isoformat() for row in already):
            continue
        owner = session.get(User, trade.user_id)
        if owner is None or type(owner.telegram_user_id) is not int or owner.telegram_user_id <= 0:
            continue
        when = valid_until.strftime("%Y-%m-%d %H:%M UTC")
        outbox.enqueue_private_notice(
            session, recipient_chat_id=owner.telegram_user_id,
            text=(f"👁️ تنتهي مراقبة {trade.asset} {_side_label(trade.side)} خلال ثلاثة أيام "
                  f"في {when} بانتهاء صلاحية التوصية المصدر · الدخول {trade.entry} · "
                  f"الوقف {trade.stop_loss} · لم تُفتح صفقة. "
                  f"الخطوة: حوّلها إلى صفقة شخصية قبل الانتهاء أو اتركها تنتهي دون نتيجة."),
            event_key=f"watch-expiry-warning:{trade.id}:{valid_until.isoformat()}",
            recommendation_id=source.id, user_trade_id=trade.id,
            payload={'supersede_scope': f"trade:{trade.id}"})
        session.add(UserTradeEvent(
            user_trade_id=trade.id, event_type=EXPIRY_WARNING_EVENT,
            event_data={"valid_until": valid_until.isoformat()}))
        warned += 1
    if warned:
        session.commit()
    return warned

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
        expire_due_pending(session, now, notifier)
        warn_watch_expiring(session, now, notifier)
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
                    keyboard=pending_reminder_keyboard([(rec.id, f"{rec.asset} · {display_ref_or_unavailable(getattr(rec, 'public_ref', None))}") for rec in chunk]),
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


def due_tracked_by_owner(session: Session, now: datetime, interval: timedelta) -> Dict[int, List[UserTrade]]:
    """Lingering tracked rows grouped by owner, for owners with at least one row whose last notice (or the row's
    own anchor: the original post time for WATCH, creation for a personal pending) is at least `interval` old.
    Read-only on trade state; the only record ever written is a TRACKED_REMINDER_SENT event per listed row."""
    last_notice = (
        session.query(
            UserTradeEvent.user_trade_id.label("tid"),
            func.max(UserTradeEvent.event_timestamp).label("last"),
        )
        .filter(UserTradeEvent.event_type == TRACKED_EVENT_TYPE)
        .group_by(UserTradeEvent.user_trade_id)
        .subquery()
    )
    rows = (
        session.query(UserTrade, last_notice.c.last).options(noload(UserTrade.events))
        .outerjoin(last_notice, last_notice.c.tid == UserTrade.id)
        .filter(
            (UserTrade.tracking_kind == "WATCH")
            & (UserTrade.status == UserTradeStatusEnum.WATCHLIST)
            & (UserTrade.original_published_at.isnot(None))
            & (UserTrade.original_published_at <= now - WATCH_LINGER_AGE)
            |
            (UserTrade.is_personal)
            & (UserTrade.status.in_([UserTradeStatusEnum.WATCHLIST, UserTradeStatusEnum.PENDING_ACTIVATION]))
            & (UserTrade.created_at <= now - PERSONAL_PENDING_LINGER_AGE)
        )
        .order_by(UserTrade.created_at.asc())
        .all()
    )
    grouped: Dict[int, List[UserTrade]] = {}
    due_owners = set()
    for trade, last in rows:
        anchor_time = _utc(last) or _utc(trade.original_published_at) or _utc(trade.created_at) or now
        if now - anchor_time >= interval:
            due_owners.add(trade.user_id)
        if last is not None and now - _utc(last) < interval:
            # Noticed within this interval: a retry must not send it again this cycle.
            continue
        grouped.setdefault(trade.user_id, []).append(trade)
    return {uid: grouped[uid] for uid in due_owners if uid in grouped}


def _tracked_line(trade) -> str:
    kind = "متابعة فقط" if trade.tracking_kind == "WATCH" else "صفقة شخصية بانتظار الدخول"
    since = _utc(trade.original_published_at) or _utc(trade.created_at)
    since_txt = since.strftime("%Y-%m-%d") if since else "غير متاح"
    ref = display_ref_or_unavailable(getattr(trade, "public_ref", None))
    return f"{ref} · {trade.asset} {_side_label(trade.side)} · {kind} · {arabic_status_label(getattr(trade, 'status', None))} · بانتظار القرار منذ {since_txt}"


def tracked_reminder_text(trades: List[UserTrade], part: int = 1, parts: int = 1) -> str:
    header = f"⏰ تنبيه: لديك {len(trades)} عنصر متابَع ما زال بانتظار قرار:"
    if parts > 1:
        header = f"⏰ تنبيه (الجزء {part}/{parts}): عناصر متابَعة بانتظار قرار:"
    lines = [header]
    for trade in trades:
        lines.append(_tracked_line(trade))
    lines.append(
        "لكل عنصر: الإلغاء ينهي التتبع دون دخول ودون نتيجة سوق؛ والمتابعة تُبقي التتبع. "
        "لا ينتهي شيء من تلقاء نفسه — يتكرر هذا التنبيه ما دام أي عنصر باقياً."
    )
    return "\n".join(lines)


async def run_tracked_reminders(notifier, session: Optional[Session] = None, now: Optional[datetime] = None) -> int:
    """Send one aggregated tracked-items notice per due owner. Returns how many notices were sent.
    Same delivery rules as the A6 pending notice: a failed send records nothing, so the next sweep retries."""
    from capitalguard.interfaces.telegram.keyboards import tracked_reminder_keyboard

    now = now or datetime.now(timezone.utc)
    interval = timedelta(hours=settings.PENDING_REMINDER_INTERVAL_HOURS)
    own_session = session is None
    if own_session:
        session = SessionLocal()
    sent = 0
    try:
        for owner_id, trades in due_tracked_by_owner(session, now, interval).items():
            owner = session.get(User, owner_id)
            chat_id = getattr(owner, "telegram_user_id", None)
            if not chat_id:
                log.warning("tracked reminder: no chat for user_id=%s", owner_id)
                continue
            chunks = [trades[i:i + MAX_RECS_PER_MESSAGE] for i in range(0, len(trades), MAX_RECS_PER_MESSAGE)]
            delivered: List[UserTrade] = []
            for part, chunk in enumerate(chunks, start=1):
                result = await notifier.send_private_text(
                    chat_id,
                    tracked_reminder_text(chunk, part=part, parts=len(chunks)),
                    keyboard=tracked_reminder_keyboard([(t.id, f"{t.asset} · {display_ref_or_unavailable(getattr(t, 'public_ref', None))}") for t in chunk]),
                )
                if result is None:
                    log.warning("tracked reminder send failed user=%s part=%s/%s; will retry next sweep", owner_id, part, len(chunks))
                    break
                delivered.extend(chunk)
                await asyncio.sleep(0.5)
            if not delivered:
                continue
            for trade in delivered:
                session.add(UserTradeEvent(
                    user_trade_id=trade.id, event_type=TRACKED_EVENT_TYPE,
                    event_data={"asset": trade.asset, "side": trade.side, "tracking_kind": trade.tracking_kind},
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
        try:
            tracked_sent = await run_tracked_reminders(notifier)
            if tracked_sent:
                log.info("tracked reminder sweep sent %s notice(s)", tracked_sent)
        except Exception:
            log.exception("tracked reminder sweep failed")
        await asyncio.sleep(CHECK_SECONDS)


def pending_for_analyst(session: Session, analyst_user_id: int) -> List[Recommendation]:
    """Every PENDING recommendation owned by this analyst, oldest first. Ownership filter is
    the privacy rule: an analyst never sees another analyst's recommendations."""
    return (
        session.query(Recommendation).options(noload(Recommendation.events))
        .filter(
            Recommendation.status == RecommendationStatusEnum.PENDING,
            Recommendation.analyst_id == analyst_user_id,
            Recommendation.native_acceptance_revision.is_(None)
            | ~Recommendation.native_acceptance_revision.startswith(PAPER_REVISION_PREFIX),
        )
        .order_by(Recommendation.created_at.asc())
        .all()
    )


def pending_command_text(rec: Recommendation, part: int, parts: int, remaining: int = 0) -> str:
    header = f"⏳ توصية بانتظار التفعيل ({part}/{parts}):" if parts > 1 else "⏳ توصية بانتظار التفعيل:"
    lines = [header, _rec_line(rec),
             "الإلغاء لا يسجّل دخولاً ولا نتيجة؛ ومتابعة المراقبة تُبقي التتبع."]
    if remaining:
        lines.append(f"(+{remaining} توصية أخرى بانتظار التفعيل — تصرّف في هذه أو شغّل /pending مرة أخرى.)")
    return "\n".join(lines)


async def send_pending_list(notifier, session: Session, db_user, sleep=asyncio.sleep) -> "tuple[int, int]":
    """/pending command (owner decision 2026-12-06, split out of #495): on demand, send the
    analyst their own PENDING recommendations as N SEPARATE messages — one per recommendation,
    oldest first — each carrying exactly the two actions of the weekly notice (Cancel / Continue
    monitoring, same `pending_reminder:*` callbacks and ownership checks). Display only: nothing
    here changes any recommendation or tracking state.

    Conventions carried over from #495: capped at MAX_RECS_PER_MESSAGE (45) messages per
    invocation (the last one names how many more remain), sends staggered 0.5s, and a failed
    send (None from the notifier — e.g. Forbidden) stops the loop instead of erroring per rec.
    The 3900-char/(part i/n) text rule is trivially satisfied: one rec line per message.
    Deliberately NOT carried over: no PENDING_REMINDER_SENT events are written. The command is
    user-invoked, and stamping viewed recs would silently reset the weekly sweep's cadence.

    Returns (found, sent): how many PENDING recs the analyst has vs how many messages delivered."""
    from capitalguard.interfaces.telegram.keyboards import pending_reminder_keyboard

    recs = pending_for_analyst(session, db_user.id)
    if not recs:
        return 0, 0
    chat_id = getattr(db_user, "telegram_user_id", None)
    if not chat_id:
        log.warning("/pending: no chat for analyst user_id=%s", db_user.id)
        return len(recs), 0
    shown = recs[:MAX_RECS_PER_MESSAGE]
    remaining = len(recs) - len(shown)
    sent = 0
    for part, rec in enumerate(shown, start=1):
        result = await notifier.send_private_text(
            chat_id,
            pending_command_text(rec, part, len(shown), remaining if part == len(shown) else 0),
            keyboard=pending_reminder_keyboard([(rec.id, f"{rec.asset} · {display_ref_or_unavailable(getattr(rec, 'public_ref', None))}")]),
        )
        if result is None:
            # No error loop: stop at the first undelivered message; the analyst can re-run.
            log.warning("/pending send failed analyst=%s at part=%s/%s; stopping", db_user.id, part, len(shown))
            break
        sent += 1
        # Stagger sends, but only BETWEEN messages: never sleep after the last one.
        if part < len(shown):
            await sleep(0.5)
    return len(recs), sent
