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
    assert f"#{rec.id}" in text and "BTCUSDT" in text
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
    assert "cancelled before activation" in outcome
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
    assert "Monitoring continues" in outcome
    s.expire_all()
    row = s.get(Recommendation, rec.id)
    assert row.status == RecommendationStatusEnum.PENDING
    assert s.query(RecommendationEvent).filter_by(recommendation_id=rec.id).count() == 0


def test_batch_view_lists_only_own_pending_oldest_first(registry):
    """Owner 68733478: batch review entry — display only, no state change."""
    from capitalguard.interfaces.telegram.management_handlers import list_pending_for_review
    s = registry()
    user, rec_new = _rec(s, 993020, age=timedelta(days=5))
    _, rec_old = _rec(s, 993020, age=timedelta(days=12))
    _, rec_active = _rec(s, 993020, status=RecommendationStatusEnum.ACTIVE, age=timedelta(days=20))
    _, rec_other = _rec(s, 993021, age=timedelta(days=30))
    recs = list_pending_for_review(s, user.id)
    assert [r.id for r in recs] == [rec_old.id, rec_new.id]
    assert s.query(RecommendationEvent).filter(
        RecommendationEvent.recommendation_id.in_([rec_old.id, rec_new.id, rec_active.id, rec_other.id])
    ).count() == 0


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
        assert f"#{r.id}" in text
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
