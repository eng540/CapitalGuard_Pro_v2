"""Outputs E reviewer-HOLD fixes (2026-12-24): declared remainder contract.

A recommendation whose written target shares total below 100% promises the
declared remainder stays open after the targets. The lifecycle must honour
that at the final target, while the D rule for an *unstated* share (the
remainder closes at the final target) stays exactly as it was.

Prices are realistic for the test day: BTCUSDT 47,762.94 on Binance at
2026-12-24 07:16 UTC (Finnhub snapshot); entry/stop/targets sit around it
as a real LONG recommendation would.
"""
import contextlib
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from capitalguard.application.services import lifecycle_service as ls_mod
from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.domain.entities import UserType
from capitalguard.domain.value_objects import declared_remainder_percent
from capitalguard.infrastructure.db.models import (
    Recommendation, RecommendationEvent, RecommendationStatusEnum,
)
from capitalguard.infrastructure.db.repository import (
    RecommendationRepository, UserRepository,
)

ENTRY, STOP, TP1, TP2 = "47763", "46800", "48600", "49500"


def _scope_for(session):
    @contextlib.contextmanager
    def scope():
        try:
            yield session
            session.commit()
        except BaseException:
            session.rollback()
            raise
    return scope


async def _run_targets(session, monkeypatch, tg_id, ref, targets):
    """Drive TP1 then TP2 through the real scalar lifecycle path."""
    user = UserRepository(session).find_or_create(
        telegram_id=tg_id, user_type=UserType.ANALYST, first_name="A")
    rec = Recommendation(
        public_ref=ref, analyst_id=user.id, asset="BTCUSDT", side="LONG",
        entry=Decimal(ENTRY), stop_loss=Decimal(STOP), targets=targets,
        status=RecommendationStatusEnum.ACTIVE, open_size_percent=Decimal("100"))
    session.add(rec)
    session.commit()
    rec_id = rec.id
    notices = []
    outbox = SimpleNamespace(enqueue_operation=lambda *a, **k: notices.append(
        (a[3] if len(a) > 3 else None, (k.get("payload") or {}).get("text", ""))))
    life = LifecycleService(RecommendationRepository(), notifier=None,
                            outbox_service=outbox)
    life._sync_tracked_trades_from_recommendation = AsyncMock()
    life._commit_and_dispatch = AsyncMock()
    life._send_reply = AsyncMock(
        side_effect=lambda *a, **k: notices.append(("direct", str(a))))
    monkeypatch.setattr(ls_mod, "session_scope", _scope_for(session))
    await life.process_tp_hit_event(rec_id, 1, Decimal(TP1))
    await life.process_tp_hit_event(rec_id, 2, Decimal(TP2))
    session.expire_all()
    fresh = session.get(Recommendation, rec_id)
    events = [e.event_type for e in session.query(RecommendationEvent)
              .filter(RecommendationEvent.recommendation_id == rec_id)
              .order_by(RecommendationEvent.id)]
    return fresh, events, notices


@pytest.mark.asyncio
async def test_declared_shares_below_100_remainder_stays_open_at_final_tp(
        db_session, monkeypatch):
    fresh, events, notices = await _run_targets(
        db_session, monkeypatch, 830001, "REC-EFIX/1",
        [{"price": TP1, "close_percent": 25}, {"price": TP2, "close_percent": 25}])
    assert events.count("TP1_HIT") == 1 and events.count("TP2_HIT") == 1
    assert events.count("PARTIAL") == 2
    assert "FINAL_CLOSE" not in events
    assert fresh.status == RecommendationStatusEnum.ACTIVE
    assert Decimal(str(fresh.open_size_percent)) == Decimal("50")
    texts = " ".join(text for _, text in notices)
    assert "تبقى مفتوحة" in texts


@pytest.mark.asyncio
async def test_unstated_share_still_closes_remainder_at_final_tp(
        db_session, monkeypatch):
    """D rule, unchanged: an unstated share is not a declared remainder."""
    fresh, events, _ = await _run_targets(
        db_session, monkeypatch, 830002, "REC-EFIX/2",
        [{"price": TP1, "close_percent": 25}, {"price": TP2, "close_percent": None}])
    assert "FINAL_CLOSE" in events
    assert fresh.status == RecommendationStatusEnum.CLOSED
    assert Decimal(str(fresh.open_size_percent)) == Decimal("0")


@pytest.mark.asyncio
async def test_declared_shares_total_100_close_at_final_tp(db_session, monkeypatch):
    fresh, events, _ = await _run_targets(
        db_session, monkeypatch, 830003, "REC-EFIX/3",
        [{"price": TP1, "close_percent": 40}, {"price": TP2, "close_percent": 60}])
    assert "FINAL_CLOSE" in events
    assert fresh.status == RecommendationStatusEnum.CLOSED
    assert Decimal(str(fresh.open_size_percent)) == Decimal("0")


def test_declared_remainder_percent_contract():
    assert declared_remainder_percent(
        [{"price": TP1, "close_percent": 25},
         {"price": TP2, "close_percent": 25}]) == Decimal("50")
    assert declared_remainder_percent(
        [{"price": TP1, "close_percent": 0},
         {"price": TP2, "close_percent": 25}]) == Decimal("75")
    assert declared_remainder_percent(
        [{"price": TP1, "close_percent": 100}]) == Decimal("0")
    # Unstated (None or absent key in a stored row) is never a declared
    # remainder; invalid stored values prove nothing either.
    assert declared_remainder_percent(
        [{"price": TP1, "close_percent": 25}, {"price": TP2}]) is None
    assert declared_remainder_percent(
        [{"price": TP1, "close_percent": None}]) is None
    assert declared_remainder_percent(
        [{"price": TP1, "close_percent": "x"}]) is None
    assert declared_remainder_percent([]) is None
    assert declared_remainder_percent(None) is None
