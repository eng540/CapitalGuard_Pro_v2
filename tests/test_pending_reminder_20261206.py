"""A6 (owner decision 2026-12-06): weekly awareness notice for PENDING recommendations that never
activated. Notice only — the system never changes state on its own; exactly two actions:
Cancel (#490 cancellation semantics) or Continue monitoring (no change)."""
import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from capitalguard.application.services import pending_reminder_service as prs
from capitalguard.config import settings
from capitalguard.infrastructure.db.models import (
    Recommendation, RecommendationEvent, RecommendationStatusEnum,
)
from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository
from capitalguard.interfaces.telegram.management_handlers import resolve_pending_reminder_callback
from tests.test_em2_pending_cancel_20261206 import _lifecycle
from tests.test_reconcile_independent_session import registry  # noqa: F401

NOW = datetime.now(timezone.utc)


def _rec(s, tg, status=RecommendationStatusEnum.PENDING, age=timedelta(days=10)):
    user = UserRepository(s).find_or_create(telegram_id=tg, first_name="A6")
    rec = Recommendation(analyst_id=user.id, asset="BTCUSDT", side="LONG", entry=D("60165"),
                         stop_loss=D("59565"), targets=[{"price": "60950", "close_percent": 100}],
                         status=status, market="Futures")
    s.add(rec)
    s.commit()
    rec.created_at = NOW - age
    s.commit()
    s.refresh(rec)
    return user, rec


def _notifier():
    return SimpleNamespace(send_private_text=AsyncMock(return_value=(1, 1)))


def _notices(s, rid):
    s.expire_all()
    return s.query(RecommendationEvent).filter_by(
        recommendation_id=rid, event_type=prs.EVENT_TYPE).count()


def test_due_pending_gets_notice_with_exactly_two_actions(registry):
    s = registry()
    user, rec = _rec(s, 993001)
    notifier = _notifier()
    sent = asyncio.run(prs.run_pending_reminders(notifier, session=s, now=NOW))
    assert sent == 1
    _, text = notifier.send_private_text.await_args.args[:2]
    assert f"#{rec.id}" not in text and "BTCUSDT" in text
    keyboard = notifier.send_private_text.await_args.kwargs["keyboard"]
    callbacks = {b.callback_data for row in keyboard.inline_keyboard for b in row}
    assert callbacks == {f"pending_reminder:cancel:{rec.id}", f"pending_reminder:continue:{rec.id}"}
    assert _notices(s, rec.id) == 1
    s.expire_all()
    row = s.get(Recommendation, rec.id)
    assert row.status == RecommendationStatusEnum.PENDING and row.entry == D("60165")


def test_fresh_pending_not_reminded(registry):
    s = registry()
    _rec(s, 993002, age=timedelta(days=1))
    notifier = _notifier()
    assert asyncio.run(prs.run_pending_reminders(notifier, session=s, now=NOW)) == 0
    notifier.send_private_text.assert_not_awaited()


def test_no_repeat_within_interval_and_repeat_after(registry):
    s = registry()
    user, rec = _rec(s, 993003)
    notifier = _notifier()
    assert asyncio.run(prs.run_pending_reminders(notifier, session=s, now=NOW)) == 1
    later = NOW + timedelta(days=2)
    assert asyncio.run(prs.run_pending_reminders(notifier, session=s, now=later)) == 0
    event = s.query(RecommendationEvent).filter_by(
        recommendation_id=rec.id, event_type=prs.EVENT_TYPE).one()
    event.event_timestamp = NOW - timedelta(days=1)
    s.commit()
    week_later = NOW + timedelta(days=6, hours=1)
    assert asyncio.run(prs.run_pending_reminders(notifier, session=s, now=week_later)) == 1
    assert _notices(s, rec.id) == 2


def test_active_and_closed_never_reminded(registry):
    s = registry()
    _rec(s, 993004, status=RecommendationStatusEnum.ACTIVE)
    _rec(s, 993005, status=RecommendationStatusEnum.CLOSED)
    notifier = _notifier()
    assert asyncio.run(prs.run_pending_reminders(notifier, session=s, now=NOW)) == 0


def test_interval_is_configurable(registry, monkeypatch):
    s = registry()
    _rec(s, 993006, age=timedelta(hours=2))
    monkeypatch.setattr(settings, "PENDING_REMINDER_INTERVAL_HOURS", 1)
    notifier = _notifier()
    assert asyncio.run(prs.run_pending_reminders(notifier, session=s, now=NOW)) == 1


def test_failed_send_records_nothing_and_retries_next_sweep(registry):
    s = registry()
    user, rec = _rec(s, 993007)
    notifier = SimpleNamespace(send_private_text=AsyncMock(return_value=None))
    assert asyncio.run(prs.run_pending_reminders(notifier, session=s, now=NOW)) == 0
    assert _notices(s, rec.id) == 0
    ok = _notifier()
    assert asyncio.run(prs.run_pending_reminders(ok, session=s, now=NOW)) == 1


def test_callback_cancel_uses_cancellation_semantics(registry):
    s = registry()
    user, rec = _rec(s, 993008)
    outcome = asyncio.run(resolve_pending_reminder_callback(
        "cancel", rec.id, user, s, _lifecycle(RecommendationRepository())))
    assert "أُلغيت التوصية قبل التفعيل" in outcome and f"#{rec.id}" not in outcome
    s.expire_all()
    row = s.get(Recommendation, rec.id)
    assert row.status == RecommendationStatusEnum.CLOSED and row.exit_price is None
    types_ = [e.event_type for e in s.query(RecommendationEvent).filter_by(recommendation_id=rec.id)]
    assert "PENDING_CANCELLED" in types_ and "FINAL_CLOSE" not in types_


def test_callback_cancel_rejects_non_owner(registry):
    s = registry()
    _, rec = _rec(s, 993009)
    other = UserRepository(s).find_or_create(telegram_id=993099, first_name="X")
    s.commit()
    with pytest.raises(PermissionError):
        asyncio.run(resolve_pending_reminder_callback(
            "cancel", rec.id, other, s, _lifecycle(RecommendationRepository())))
    s.expire_all()
    assert s.get(Recommendation, rec.id).status == RecommendationStatusEnum.PENDING


def test_callback_cancel_on_activated_fails_without_change(registry):
    s = registry()
    user, rec = _rec(s, 993010, status=RecommendationStatusEnum.ACTIVE)
    with pytest.raises(ValueError):
        asyncio.run(resolve_pending_reminder_callback(
            "cancel", rec.id, user, s, _lifecycle(RecommendationRepository())))
    s.rollback()
    s.expire_all()
    assert s.get(Recommendation, rec.id).status == RecommendationStatusEnum.ACTIVE


def test_callback_continue_changes_nothing(registry):
    s = registry()
    user, rec = _rec(s, 993011)
    outcome = asyncio.run(resolve_pending_reminder_callback(
        "continue", rec.id, user, s, _lifecycle(RecommendationRepository())))
    assert "تستمر المراقبة" in outcome
    s.expire_all()
    row = s.get(Recommendation, rec.id)
    assert row.status == RecommendationStatusEnum.PENDING
    assert s.query(RecommendationEvent).filter_by(recommendation_id=rec.id).count() == 0


def test_one_aggregated_notice_per_analyst_lists_all_pending(registry):
    """Owner 68768466: ONE aggregated weekly notice per analyst, no per-rec clock — a fresh
    pending of the same analyst is listed too, and all listed recs get the cadence event."""
    s = registry()
    user, rec_due = _rec(s, 993030, age=timedelta(days=10))
    _, rec_due2 = _rec(s, 993030, age=timedelta(days=9))
    _, rec_fresh = _rec(s, 993030, age=timedelta(days=1))
    notifier = _notifier()
    sent = asyncio.run(prs.run_pending_reminders(notifier, session=s, now=NOW))
    assert sent == 1
    _, text = notifier.send_private_text.await_args.args[:2]
    for r in (rec_due, rec_due2, rec_fresh):
        assert f"#{r.id}" not in text
    assert sum(1 for line in text.split("\n") if "BTCUSDT" in line) == 3
    callbacks = {b.callback_data for row in notifier.send_private_text.await_args.kwargs["keyboard"].inline_keyboard for b in row}
    assert callbacks == {f"pending_reminder:{a}:{r.id}" for r in (rec_due, rec_due2, rec_fresh) for a in ("cancel", "continue")}
    for r in (rec_due, rec_due2, rec_fresh):
        assert _notices(s, r.id) == 1


def test_other_analyst_not_included(registry):
    s = registry()
    _rec(s, 993031, age=timedelta(days=10))
    _rec(s, 993032, age=timedelta(days=1))
    notifier = _notifier()
    assert asyncio.run(prs.run_pending_reminders(notifier, session=s, now=NOW)) == 1
    assert notifier.send_private_text.await_args.args[0] == 993031


def test_chunking_splits_long_lists_within_telegram_limits(registry):
    """An analyst with more pending recs than one message can hold gets several messages,
    each inside the 100-button / 4096-char limits, and only delivered chunks are recorded."""
    s = registry()
    user = UserRepository(s).find_or_create(telegram_id=993040, first_name="A6")
    made = []
    for i in range(50):
        rec = Recommendation(analyst_id=user.id, asset="BTCUSDT", side="LONG", entry=D("60165"),
                             stop_loss=D("59565"), targets=[{"price": "60950", "close_percent": 100}],
                             status=RecommendationStatusEnum.PENDING, market="Futures")
        s.add(rec)
        made.append(rec)
    s.commit()
    for rec in made:
        rec.created_at = NOW - timedelta(days=10)
    s.commit()
    notifier = _notifier()
    sent = asyncio.run(prs.run_pending_reminders(notifier, session=s, now=NOW))
    assert sent == 1
    calls = notifier.send_private_text.await_args_list
    assert len(calls) == 2  # 45 + 5
    total_buttons = 0
    for call in calls:
        text = call.args[1]
        kb = call.kwargs["keyboard"]
        assert len(text) <= prs.MAX_TEXT_CHARS + 300  # header/footer headroom
        buttons = sum(len(row) for row in kb.inline_keyboard)
        total_buttons += buttons
        assert buttons <= 100
    assert total_buttons == 100  # 50 recs x 2 actions
    for rec in made:
        assert _notices(s, rec.id) == 1


def test_partial_chunk_failure_records_only_delivered(registry):
    """If the second chunk fails to send, only the delivered chunk's recs get the cadence event;
    the rest are retried next sweep."""
    s = registry()
    user = UserRepository(s).find_or_create(telegram_id=993041, first_name="A6")
    made = []
    for i in range(46):
        rec = Recommendation(analyst_id=user.id, asset="BTCUSDT", side="LONG", entry=D("60165"),
                             stop_loss=D("59565"), targets=[{"price": "60950", "close_percent": 100}],
                             status=RecommendationStatusEnum.PENDING, market="Futures")
        s.add(rec)
        made.append(rec)
    s.commit()
    for rec in made:
        rec.created_at = NOW - timedelta(days=10)
    s.commit()
    notifier = SimpleNamespace(send_private_text=AsyncMock(side_effect=[(1, 1), None]))
    sent = asyncio.run(prs.run_pending_reminders(notifier, session=s, now=NOW))
    assert sent == 1
    recorded = {r.recommendation_id for r in s.query(RecommendationEvent).filter_by(event_type=prs.EVENT_TYPE).all()}
    assert len(recorded) == 45
    assert made[45].id not in recorded


def test_callback_edit_keeps_keyboard_without_acted_row(registry, monkeypatch):
    """Waffar #495 review: the callback must not replace the whole text (which dropped the
    keyboard). It marks the acted line and rebuilds the keyboard minus that row."""
    from capitalguard.interfaces.telegram.keyboards import pending_reminder_keyboard
    import capitalguard.interfaces.telegram.management_handlers as mh
    monkeypatch.setattr(mh, "get_service", lambda *a, **k: None)
    s = registry()
    user, rec1 = _rec(s, 993042, age=timedelta(days=10))
    _, rec2 = _rec(s, 993042, age=timedelta(days=9))
    db_user = SimpleNamespace(id=user.id, telegram_user_id=993042)
    text = ("⏰ Awareness notice: you have 2 pending recommendation(s) that never activated:\n"
            f"#{rec1.id} BTCUSDT LONG · entry 60165 · pending since 2026-11-26\n"
            f"#{rec2.id} BTCUSDT LONG · entry 60165 · pending since 2026-11-27")
    query = SimpleNamespace(
        data=f"pending_reminder:continue:{rec1.id}",
        answer=AsyncMock(),
        message=SimpleNamespace(
            text=text,
            reply_markup=pending_reminder_keyboard([rec1.id, rec2.id]),
        ),
        edit_message_text=AsyncMock(),
    )
    update = SimpleNamespace(callback_query=query, effective_user=SimpleNamespace(id=993042))
    context = SimpleNamespace()
    asyncio.run(mh.on_pending_reminder_callback(update, context))
    query.answer.assert_awaited_once()
    query.edit_message_text.assert_awaited_once()
    new_text = query.edit_message_text.await_args.args[0]
    new_kb = query.edit_message_text.await_args.kwargs["reply_markup"]
    assert "👁 تستمر المراقبة" in new_text
    callbacks = {b.callback_data for row in new_kb.inline_keyboard for b in row}
    assert callbacks == {f"pending_reminder:{a}:{rec2.id}" for a in ("cancel", "continue")}
    # Continue monitoring never touches state.
    assert s.query(RecommendationEvent).filter_by(recommendation_id=rec1.id).count() == 0


def test_callback_edit_last_row_drops_keyboard(registry, monkeypatch):
    """Acting on the only rec on a notice leaves the marked text with no keyboard."""
    from capitalguard.interfaces.telegram.keyboards import pending_reminder_keyboard
    import capitalguard.interfaces.telegram.management_handlers as mh
    monkeypatch.setattr(mh, "get_service", lambda *a, **k: None)
    s = registry()
    user, rec1 = _rec(s, 993043, age=timedelta(days=10))
    db_user = SimpleNamespace(id=user.id, telegram_user_id=993043)
    query = SimpleNamespace(
        data=f"pending_reminder:continue:{rec1.id}",
        answer=AsyncMock(),
        message=SimpleNamespace(
            text=f"⏰ notice\n#{rec1.id} BTCUSDT LONG · entry 60165 · pending since 2026-11-26",
            reply_markup=pending_reminder_keyboard([rec1.id]),
        ),
        edit_message_text=AsyncMock(),
    )
    asyncio.run(mh.on_pending_reminder_callback(SimpleNamespace(callback_query=query, effective_user=SimpleNamespace(id=993043)), SimpleNamespace()))
    assert query.edit_message_text.await_args.kwargs["reply_markup"] is None
    assert "👁 تستمر المراقبة" in query.edit_message_text.await_args.args[0]


def test_forbidden_send_is_info_not_error(caplog):
    """A blocked bot (Forbidden) must not log an error per sweep forever."""
    import logging
    from telegram.error import Forbidden
    from capitalguard.infrastructure.notify.telegram import TelegramNotifier
    notifier = TelegramNotifier.__new__(TelegramNotifier)
    notifier.bot = SimpleNamespace(send_message=AsyncMock(side_effect=Forbidden("bot was blocked by the user")))
    with caplog.at_level(logging.DEBUG):
        result = asyncio.run(notifier._send_text(123, "hi"))
    assert result is None
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert errors == []


def test_text_cap_splits_before_the_rec_count_cap(registry):
    """Waffar #495 follow-up: 20 recs with long asset names exceed 3900 chars well under the
    45-rec cap, so only MAX_TEXT_CHARS can split them. Removing the char cap fails this."""
    s = registry()
    user = UserRepository(s).find_or_create(telegram_id=993042, first_name="A6")
    made = []
    for i in range(20):
        rec = Recommendation(analyst_id=user.id, asset="X" * 220, side="LONG", entry=D("60165"),
                             stop_loss=D("59565"), targets=[{"price": "60950", "close_percent": 100}],
                             status=RecommendationStatusEnum.PENDING, market="Futures")
        s.add(rec)
        made.append(rec)
    s.commit()
    for rec in made:
        rec.created_at = NOW - timedelta(days=10)
    s.commit()
    assert len(made) < prs.MAX_RECS_PER_MESSAGE
    chunks = prs.chunk_recs(made)
    assert len(chunks) >= 2
    for chunk in chunks:
        assert len(prs.reminder_text(chunk, 1, len(chunks))) <= 4096


def test_retry_after_partial_delivery_lists_only_unstamped(registry):
    """Waffar #495 follow-up: after chunk 1 was delivered and stamped and chunk 2 failed, the
    next sweep must send ONLY the undelivered rec, never repeat the delivered 45."""
    s = registry()
    user = UserRepository(s).find_or_create(telegram_id=993043, first_name="A6")
    made = []
    for i in range(46):
        rec = Recommendation(analyst_id=user.id, asset="BTCUSDT", side="LONG", entry=D("60165"),
                             stop_loss=D("59565"), targets=[{"price": "60950", "close_percent": 100}],
                             status=RecommendationStatusEnum.PENDING, market="Futures")
        s.add(rec)
        made.append(rec)
    s.commit()
    for rec in made:
        rec.created_at = NOW - timedelta(days=10)
    s.commit()
    first = SimpleNamespace(send_private_text=AsyncMock(side_effect=[(1, 1), None]))
    asyncio.run(prs.run_pending_reminders(first, session=s, now=NOW))
    second = _notifier()
    assert asyncio.run(prs.run_pending_reminders(second, session=s, now=NOW)) == 1
    assert second.send_private_text.await_count == 1
    text = second.send_private_text.await_args.args[1]
    assert all(f"#{r.id} " not in text for r in made)
    assert sum(1 for line in text.split("\n") if "BTCUSDT" in line) == 1


def test_notice_line_format_is_pinned_for_callback_marker_binding():
    """Arabic presenter: the line starts with the qualified ref or «المرجع غير متاح»,
    never the row id; the callback marker binding must match this prefix."""
    rec = SimpleNamespace(id=777, asset="BTCUSDT", side="LONG", entry=D("1"), created_at=NOW)
    assert prs._rec_line(rec).startswith("المرجع غير متاح · ")
    assert "#777" not in prs.reminder_text([rec])


def test_notice_exactly_one_interval_old_is_listed_again(registry):
    """Waffar #502 note: boundary of the retry-skip. A rec noticed exactly `interval` ago is due
    again (>=), one second less is skipped. Flipping the comparison fails this."""
    s = registry()
    user, rec = _rec(s, 993044, age=timedelta(days=30))
    interval = timedelta(hours=settings.PENDING_REMINDER_INTERVAL_HOURS)
    s.add(RecommendationEvent(recommendation_id=rec.id, event_type=prs.EVENT_TYPE, event_data={},
                              event_timestamp=NOW - interval))
    s.commit()
    assert [r.id for rs in prs.due_pending_by_analyst(s, NOW, interval).values() for r in rs] == [rec.id]
    ev = s.query(RecommendationEvent).filter_by(recommendation_id=rec.id, event_type=prs.EVENT_TYPE).one()
    ev.event_timestamp = NOW - interval + timedelta(seconds=1)
    s.commit()
    assert prs.due_pending_by_analyst(s, NOW, interval) == {}


def test_stale_cancel_does_not_claim_an_already_closed_recommendation_was_cancelled(registry):
    s = registry()
    user, rec = _rec(s, 993052, status=RecommendationStatusEnum.CLOSED)
    rec.exit_price = D('60950')
    s.add(RecommendationEvent(recommendation_id=rec.id, event_type='FINAL_CLOSE'))
    s.commit()
    with pytest.raises(ValueError, match='already closed; no cancellation was recorded by this action'):
        asyncio.run(resolve_pending_reminder_callback(
            'cancel', rec.id, user, s, _lifecycle(RecommendationRepository())))
    s.rollback()
    assert s.get(Recommendation, rec.id).exit_price == D('60950')
    assert [e.event_type for e in s.query(RecommendationEvent).filter_by(recommendation_id=rec.id)] == ['FINAL_CLOSE']
