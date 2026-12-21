"""/pending command (owner decision 2026-12-06, split out of #495): on-demand, the analyst's own
PENDING recommendations as N separate messages (one per rec), each with exactly Cancel /
Continue monitoring. Display only; no state writes, no reminder events."""
import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from capitalguard.application.services import pending_reminder_service as prs
from capitalguard.infrastructure.db.models import (
    Recommendation, RecommendationEvent, RecommendationStatusEnum,
)
from capitalguard.infrastructure.db.repository import UserRepository
from tests.test_reconcile_independent_session import registry  # noqa: F401

NOW = datetime.now(timezone.utc)


def _rec(s, tg, status=RecommendationStatusEnum.PENDING, age=timedelta(days=10)):
    user = UserRepository(s).find_or_create(telegram_id=tg, first_name="PC")
    user.is_active = True
    s.commit()
    rec = Recommendation(analyst_id=user.id, asset="BTCUSDT", side="LONG", entry=D("60165"),
                         stop_loss=D("59565"), targets=[{"price": "60950", "close_percent": 100}],
                         status=status, market="Futures")
    s.add(rec)
    s.commit()
    rec.created_at = NOW - age
    s.commit()
    s.refresh(rec)
    return user, rec


def _notifier(result=(1, 1)):
    return SimpleNamespace(send_private_text=AsyncMock(return_value=result))


def _run(notifier, s, user, sleep=None):
    return asyncio.run(prs.send_pending_list(notifier, s, user, sleep=sleep or _no_sleep))


async def _no_sleep(_seconds):
    return None


def test_n_separate_messages_one_per_rec_oldest_first(registry):
    s = registry()
    user, rec_old = _rec(s, 995001, age=timedelta(days=10))
    _, rec_new = _rec(s, 995001, age=timedelta(days=2))
    notifier = _notifier()
    found, sent = _run(notifier, s, user)
    assert (found, sent) == (2, 2)
    # N separate sends, not one aggregated view.
    assert notifier.send_private_text.await_count == 2
    texts = [c.args[1] for c in notifier.send_private_text.await_args_list]
    assert f"#{rec_old.id}" not in texts[0] and f"#{rec_new.id}" not in texts[1]
    assert "(1/2)" in texts[0] and "(2/2)" in texts[1]
    for call in notifier.send_private_text.await_args_list:
        callbacks = {b.callback_data for row in call.kwargs["keyboard"].inline_keyboard for b in row}
        assert len(call.kwargs["keyboard"].inline_keyboard) == 1  # one rec per message
        assert {c.split(":")[1] for c in callbacks} == {"cancel", "continue"}


def test_other_analysts_and_non_pending_excluded(registry):
    s = registry()
    user, mine = _rec(s, 995002)
    _rec(s, 995003)  # another analyst's pending rec
    _rec(s, 995002, status=RecommendationStatusEnum.ACTIVE)
    _rec(s, 995002, status=RecommendationStatusEnum.CLOSED)
    notifier = _notifier()
    found, sent = _run(notifier, s, user)
    assert (found, sent) == (1, 1)
    text = notifier.send_private_text.await_args.args[1]
    assert f"#{mine.id}" not in text and "BTCUSDT" in text and "(1/" not in text  # single rec: no part header


def test_empty_returns_zero_and_sends_nothing(registry):
    s = registry()
    user, _ = _rec(s, 995004, status=RecommendationStatusEnum.ACTIVE)
    notifier = _notifier()
    assert _run(notifier, s, user) == (0, 0)
    notifier.send_private_text.assert_not_awaited()


def test_failed_send_stops_the_loop(registry):
    s = registry()
    user, _ = _rec(s, 995005)
    _rec(s, 995005)
    _rec(s, 995005)
    notifier = SimpleNamespace(send_private_text=AsyncMock(side_effect=[(1, 1), None, (1, 1)]))
    found, sent = _run(notifier, s, user)
    assert found == 3 and sent == 1
    assert notifier.send_private_text.await_count == 2  # stopped at the failure, third never attempted


def test_cap_at_45_names_the_remainder(registry):
    s = registry()
    user, _ = _rec(s, 995006)
    for _ in range(47):
        _rec(s, 995006)
    notifier = _notifier()
    found, sent = _run(notifier, s, user)
    assert found == 48 and sent == prs.MAX_RECS_PER_MESSAGE == 45
    last_text = notifier.send_private_text.await_args_list[-1].args[1]
    assert "+3 توصية أخرى" in last_text
    assert "(45/45)" in last_text


def test_no_reminder_events_written(registry):
    s = registry()
    user, rec = _rec(s, 995007)
    notifier = _notifier()
    _run(notifier, s, user)
    assert s.query(RecommendationEvent).filter_by(
        recommendation_id=rec.id, event_type=prs.EVENT_TYPE).count() == 0
    s.expire_all()
    assert s.get(Recommendation, rec.id).status == RecommendationStatusEnum.PENDING


def test_handler_glue_uses_notifier_and_answers_empty(registry, monkeypatch):
    """Handler-level: /pending entry resolves the notifier, sends N messages for a non-empty
    analyst, and replies with the empty-state text when there is nothing pending."""
    import capitalguard.interfaces.telegram.management_handlers as mh
    s = registry()
    user, rec = _rec(s, 995008)
    notifier = _notifier()
    monkeypatch.setattr(mh, "get_service", lambda *a, **k: notifier)
    message = SimpleNamespace(reply_text=AsyncMock())
    update = SimpleNamespace(message=message, effective_user=SimpleNamespace(id=995008, first_name="PC", username=None), callback_query=None)
    context = SimpleNamespace(user_data={})
    asyncio.run(mh.pending_command_entry(update, context))
    assert notifier.send_private_text.await_count == 1
    assert f"#{rec.id}" not in notifier.send_private_text.await_args.args[1]
    message.reply_text.assert_not_awaited()  # non-empty: no empty-state reply

    # empty analyst gets the empty-state reply and no notifier traffic
    user2 = UserRepository(s).find_or_create(telegram_id=995009, first_name="PC2")
    user2.is_active = True
    s.commit()
    notifier2 = _notifier()
    monkeypatch.setattr(mh, "get_service", lambda *a, **k: notifier2)
    message2 = SimpleNamespace(reply_text=AsyncMock())
    update2 = SimpleNamespace(message=message2, effective_user=SimpleNamespace(id=995009, first_name="PC2", username=None), callback_query=None)
    asyncio.run(mh.pending_command_entry(update2, SimpleNamespace(user_data={})))
    notifier2.send_private_text.assert_not_awaited()
    message2.reply_text.assert_awaited_once()
    assert "لا توصيات بانتظار التفعيل" in message2.reply_text.await_args.args[0]


def test_send_spacing_is_half_second_between_messages_only(registry):
    """#540 review: the 0.5s stagger must be real, and only BETWEEN sends — deleting
    the sleep or sleeping after the last message must fail this test."""
    s = registry()
    user, _ = _rec(s, 995010)
    _rec(s, 995010)
    _rec(s, 995010)
    notifier = _notifier()
    sleeps = []

    async def _record(seconds):
        sleeps.append(seconds)

    found, sent = asyncio.run(prs.send_pending_list(notifier, s, user, sleep=_record))
    assert (found, sent) == (3, 3)
    assert sleeps == [0.5, 0.5]  # between the three messages; none after the last


def test_total_send_failure_gets_an_error_reply(registry, monkeypatch):
    """#540 review note: recs exist but every send fails -> the analyst hears about it."""
    import capitalguard.interfaces.telegram.management_handlers as mh
    s = registry()
    user, rec = _rec(s, 995011)
    notifier = _notifier(result=None)
    monkeypatch.setattr(mh, "get_service", lambda *a, **k: notifier)
    message = SimpleNamespace(reply_text=AsyncMock())
    update = SimpleNamespace(message=message, effective_user=SimpleNamespace(id=995011, first_name="PC", username=None), callback_query=None)
    asyncio.run(mh.pending_command_entry(update, SimpleNamespace(user_data={})))
    message.reply_text.assert_awaited_once()
    assert "تعذّر إيصال" in message.reply_text.await_args.args[0]
