"""Delivery order: a tracked follower's private notice is durably enqueued AFTER the source change commits
(not sent from inside the follower loop under the row locks; outputs-C durable private box), and never
when the change is rolled back."""
import asyncio
from decimal import Decimal as D
from unittest.mock import AsyncMock

import pytest

from capitalguard.application.services.lifecycle_service import FOLLOWER_NOTICES_KEY
from capitalguard.infrastructure.db.models import (
    PublicationDelivery, Recommendation, RecommendationStatusEnum, UserTrade, UserTradeStatusEnum,
)
from capitalguard.infrastructure.db.repository import RecommendationRepository
from tests.test_em2_pending_cancel_20261206 import _lifecycle, _pending_rec
from tests.test_reconcile_independent_session import registry  # noqa: F401


def _follower(s, rec, user):
    t = UserTrade(user_id=user.id, source_recommendation_id=rec.id, source_type="TRACKED_RECOMMENDATION",
                  asset="BTCUSDT", side="LONG", entry=D("60165"), stop_loss=D("59565"),
                  targets=[{"price": "60950", "close_percent": 100.0}],
                  status=UserTradeStatusEnum.PENDING_ACTIVATION, open_size_percent=D("100"))
    s.add(t)
    s.commit()
    return t


def _wire(life, s, log):
    orig = s.commit

    def commit(*a, **k):
        log.append("COMMIT")
        return orig(*a, **k)

    s.commit = commit

    async def send(chat_id, text):
        log.append(("SEND", chat_id, text))

    life.notifier.send_private_text = send


def test_follower_notice_is_sent_after_commit(registry):
    s = registry()
    user, rec = _pending_rec(s, 992001)
    _follower(s, rec, user)
    life = _lifecycle(RecommendationRepository())
    log = []
    _wire(life, s, log)
    asyncio.run(life.close_recommendation_async(rec.id, str(user.telegram_user_id), D("60000"), s, reason="MANUAL_CLOSE"))
    assert not [e for e in log if isinstance(e, tuple)], log  # no direct send inside/after the loop
    calls = life.outbox_service.enqueue_private_notice.call_args_list
    assert len(calls) == 1
    assert calls[0].kwargs["recipient_chat_id"] == user.telegram_user_id
    assert "أُلغيت التوصية المصدر" in calls[0].kwargs["text"]
    assert "Source Recommendation Cancelled" not in calls[0].kwargs["text"]
    assert FOLLOWER_NOTICES_KEY not in s.info


def test_no_follower_notice_when_the_commit_fails(registry):
    s = registry()
    user, rec = _pending_rec(s, 992002)
    _follower(s, rec, user)
    life = _lifecycle(RecommendationRepository())
    log = []
    _wire(life, s, log)

    def boom(*a, **k):
        raise RuntimeError("commit failed")

    life.notify_reply = AsyncMock(return_value=None)  # keep the failure inside the commit in _commit_and_dispatch
    s.commit = boom
    with pytest.raises(RuntimeError):
        asyncio.run(life.close_recommendation_async(rec.id, str(user.telegram_user_id), D("60000"), s, reason="MANUAL_CLOSE"))
    assert not [e for e in log if isinstance(e, tuple)], log
    assert FOLLOWER_NOTICES_KEY not in s.info


def test_identity_lookup_failure_after_commit_is_non_fatal_and_change_stays_committed(registry):
    s = registry()
    user, rec = _pending_rec(s, 992003)
    t = _follower(s, rec, user)
    life = _lifecycle(RecommendationRepository())
    log = []
    _wire(life, s, log)

    def bad_identity(*a, **k):
        raise RuntimeError("db read failed")

    life._trade_identity_context = bad_identity
    asyncio.run(life.close_recommendation_async(rec.id, str(user.telegram_user_id), D("60000"), s, reason="MANUAL_CLOSE"))
    s.expire_all()
    assert s.get(Recommendation, rec.id).status == RecommendationStatusEnum.CLOSED
    assert s.get(UserTrade, t.id).status == UserTradeStatusEnum.CANCELLED
    assert not [e for e in log if isinstance(e, tuple)]


def test_stale_notice_from_an_attempt_that_never_reached_the_commit_is_not_sent_later(registry):
    s = registry()
    user, rec = _pending_rec(s, 992004)
    _follower(s, rec, user)
    life = _lifecycle(RecommendationRepository())
    log = []
    _wire(life, s, log)
    life.notify_reply = AsyncMock(side_effect=RuntimeError("failed before commit"))
    with pytest.raises(RuntimeError):
        asyncio.run(life.close_recommendation_async(rec.id, str(user.telegram_user_id), D("60000"), s, reason="MANUAL_CLOSE"))
    s.rollback()
    assert not [e for e in log if isinstance(e, tuple)]
    user2, rec2 = _pending_rec(s, 992005)  # a different, unrelated change on the same session
    life.notify_reply = AsyncMock(return_value=None)
    asyncio.run(life.close_recommendation_async(rec2.id, str(user2.telegram_user_id), D("60000"), s, reason="MANUAL_CLOSE"))
    assert not [e for e in log if isinstance(e, tuple)], log  # rec2 has no follower and rec's notice was dropped


def test_any_rollback_drops_queued_follower_notices(registry):
    """Review note 1: a failure that rolls back outside _commit_and_dispatch must not leave notices for a later commit."""
    s = registry()
    user, rec = _pending_rec(s, 992101)
    _follower(s, rec, user)
    life = _lifecycle(RecommendationRepository())
    log = []
    _wire(life, s, log)
    life.notify_reply = AsyncMock(side_effect=RuntimeError("failed before commit"))
    with pytest.raises(RuntimeError):
        asyncio.run(life.close_recommendation_async(rec.id, str(user.telegram_user_id), D("60000"), s, reason="MANUAL_CLOSE"))
    assert FOLLOWER_NOTICES_KEY in s.info  # queued, nothing committed yet
    s.rollback()
    assert FOLLOWER_NOTICES_KEY not in s.info
    # an unrelated later commit on the same session sends nothing
    s.add(Recommendation(analyst_id=user.id, asset="ETHUSDT", side="LONG", entry=D("1"), stop_loss=D("0.5"),
                         targets=[{"price": "2", "close_percent": 100}], status=RecommendationStatusEnum.PENDING, market="Futures"))
    s.commit()
    assert not [e for e in log if isinstance(e, tuple)]


def test_savepoint_rollback_keeps_queued_notices(registry):
    s = registry()
    from sqlalchemy import text
    s.execute(text("select 1"))  # an outer transaction exists, so begin_nested is a real SAVEPOINT
    s.info[FOLLOWER_NOTICES_KEY] = [("t", "title", "detail", "AUTO")]
    sp = s.begin_nested()
    sp.rollback()
    assert FOLLOWER_NOTICES_KEY in s.info


def test_notice_still_sent_when_commit_succeeded_but_card_update_failed(registry):
    """Review note 3: committed-but-dispatch-failed branch still tells the follower (the change is real)."""
    s = registry()
    user, rec = _pending_rec(s, 992102)
    _follower(s, rec, user)
    life = _lifecycle(RecommendationRepository())
    log = []
    _wire(life, s, log)
    life.notify_card_update = AsyncMock(side_effect=RuntimeError("card update failed"))
    with pytest.raises(RuntimeError):
        asyncio.run(life.close_recommendation_async(rec.id, str(user.telegram_user_id), D("60000"), s, reason="MANUAL_CLOSE"))
    assert not [e for e in log if isinstance(e, tuple)], log
    assert life.outbox_service.enqueue_private_notice.call_count == 1  # durable notice survives dispatch failure
