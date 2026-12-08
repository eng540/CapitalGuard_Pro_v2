"""After Follow, the replay's result reaches the follower as ONE private card (nothing published)."""
import asyncio
from contextlib import nullcontext
from datetime import datetime, timezone
from decimal import Decimal as D
from unittest.mock import AsyncMock, MagicMock

import pytest

from capitalguard.application.services import lifecycle_service as lifecycle_module
from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.infrastructure.db.models import UserTrade, UserTradeStatus
from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository

AT = datetime(2026, 12, 8, 10, 30, tzinfo=timezone.utc)
R = LifecycleService.render_watch_replay_card


def test_stop_target_expiry_marked_and_partial_each_have_their_own_text():
    stop = R(5, "BTCUSDT", "SHORT", {"status": "ENDED", "reason": "STOP_TOUCHED", "at": AT, "ambiguous": False}, closed=True)
    tp = R(5, "BTCUSDT", "SHORT", {"status": "ENDED", "reason": "TARGET_REACHED", "at": AT, "ambiguous": False}, closed=True)
    exp = R(5, "BTCUSDT", "SHORT", {"status": "ENDED", "reason": "EXPIRED", "at": AT, "ambiguous": False}, closed=True)
    mk = R(5, "BTCUSDT", "SHORT", {"status": "MARKED", "marker": AT})
    part = R(5, "BTCUSDT", "SHORT", {"status": "PARTIAL"})
    assert "السعر لمس مستوى الوقف بعد النشر" in stop and "لم يُفحص الدخول" in stop and "2026-12-08 10:30 UTC" in stop and "أُغلقت المتابعة" in stop
    assert "السعر لمس مستوى الهدف الأول بعد النشر" in tp and "30 يومًا" in exp
    assert "لم يُلمس الوقف" in mk and "مستمرة" in mk and "أُغلقت" not in mk
    assert "غير مكتملة" in part
    for t in (stop, tp, exp, mk, part):
        assert "#5" in t and "لم يُنشر شيء" in t and "الدخول" in t       # honest about scope, nothing published


def test_a_same_candle_tie_says_the_stop_was_counted_first():
    t = R(5, "BTCUSDT", "LONG", {"status": "ENDED", "reason": "STOP_TOUCHED", "at": AT, "ambiguous": True})
    assert "احتُسب الوقف أولًا" in t
    assert "احتُسب الوقف أولًا" not in R(5, "BTCUSDT", "LONG", {"status": "ENDED", "reason": "STOP_TOUCHED", "at": AT, "ambiguous": False})


@pytest.mark.parametrize("res", [{"status": "SKIPPED"}, {"status": "IN_FLIGHT"}, {}])
def test_nothing_to_say_sends_nothing(res):
    assert R(5, "BTCUSDT", "LONG", res) is None


@pytest.fixture
def life(monkeypatch, db_session):
    monkeypatch.setattr(lifecycle_module, "session_scope", lambda: nullcontext(db_session))
    notifier = MagicMock()
    notifier.send_private_text = AsyncMock()
    return LifecycleService(repo=RecommendationRepository(), notifier=notifier)


def _item(db_session, tid, kind="WATCH"):
    user = UserRepository(db_session).find_or_create(telegram_id=tid, first_name="W")
    t = UserTrade(user_id=user.id, asset="BTCUSDT", side="SHORT", entry=D("50500"), stop_loss=D("51000"), targets=[{"price": "48000", "close_percent": 100.0}],
                  status=UserTradeStatus.WATCHLIST, tracking_kind=kind, source_type="FORWARD", original_published_at=AT)
    db_session.add(t)
    db_session.commit()
    return t


def test_the_follower_receives_the_card_and_only_the_follower(db_session, life):
    t = _item(db_session, 96001)
    life.replay_watch_item_async = AsyncMock(return_value={"status": "MARKED", "marker": AT})
    r = asyncio.run(life.replay_watch_item_and_notify_async(t.id))
    assert r["status"] == "MARKED"
    life.notifier.send_private_text.assert_awaited_once()
    chat_id, text = life.notifier.send_private_text.await_args.args
    assert chat_id == 96001 and f"#{t.id}" in text


def test_a_failing_send_never_changes_the_replay_result(db_session, life):
    t = _item(db_session, 96002)
    life.replay_watch_item_async = AsyncMock(return_value={"status": "PARTIAL"})
    life.notifier.send_private_text = AsyncMock(side_effect=RuntimeError("down"))
    assert asyncio.run(life.replay_watch_item_and_notify_async(t.id)) == {"status": "PARTIAL"}


def test_no_card_for_a_skipped_replay_or_a_personal_item(db_session, life):
    t = _item(db_session, 96003)
    life.replay_watch_item_async = AsyncMock(return_value={"status": "SKIPPED"})
    asyncio.run(life.replay_watch_item_and_notify_async(t.id))
    p = _item(db_session, 96004, kind="PERSONAL")
    life.replay_watch_item_async = AsyncMock(return_value={"status": "MARKED", "marker": AT})
    asyncio.run(life.replay_watch_item_and_notify_async(p.id))
    life.notifier.send_private_text.assert_not_awaited()


def test_partial_wording_is_pinned():
    t = R(5, "BTCUSDT", "LONG", {"status": "PARTIAL"})
    assert "بيانات السوق غير مكتملة، لذلك لم تكتمل المحاكاة ولم تُسجَّل نتيجة." in t and "أُغلقت" not in t


def test_the_card_says_closed_only_when_the_item_really_is_closed():
    ended = {"status": "ENDED", "reason": "STOP_TOUCHED", "at": AT, "ambiguous": False}
    assert "أُغلقت المتابعة" in R(5, "BTCUSDT", "LONG", ended, closed=True)
    not_closed = R(5, "BTCUSDT", "LONG", ended, closed=False)
    assert "أُغلقت" not in not_closed and "لم تُسجَّل نتيجة نهائية" in not_closed


def test_the_notice_reads_the_stored_state_not_the_replay_claim(db_session, life):
    t = _item(db_session, 96010)                                     # still WATCHLIST although the replay claims ENDED (an event skipped by the boundary)
    life.replay_watch_item_async = AsyncMock(return_value={"status": "ENDED", "reason": "STOP_TOUCHED", "at": AT, "ambiguous": False})
    asyncio.run(life.replay_watch_item_and_notify_async(t.id))
    text = life.notifier.send_private_text.await_args.args[1]
    assert "أُغلقت" not in text and "لم تُسجَّل نتيجة نهائية" in text
    t2 = _item(db_session, 96011)
    t2.status = UserTradeStatus.CANCELLED
    db_session.commit()
    asyncio.run(life.replay_watch_item_and_notify_async(t2.id))
    assert "أُغلقت المتابعة" in life.notifier.send_private_text.await_args.args[1]
