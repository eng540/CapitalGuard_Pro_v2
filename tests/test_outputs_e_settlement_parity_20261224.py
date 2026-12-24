"""Reviewer HOLD on d3167b3f: the two native paths for the same row
built different settlement ledgers.

LIMIT, stored open 0.00, targets [null], TP1 recorded at 1948 and a
documented PARTIAL of 99.999 at 1948: recovery carried the recorded
99.999 once, but the repeat callback computed 100 - 99.999 = 0.001
first, never looked for the matching PARTIAL, and appended the
unevidenced 0.001 to the exits ledger. One shared settlement-ledger
builder now serves recovery, the callback, and the follower/personal
stuck writers, so the same state produces the same record.
"""
import contextlib
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from capitalguard.application.services import lifecycle_service as ls_mod
from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.domain.entities import UserType
from capitalguard.infrastructure.db.models import (
    Recommendation, RecommendationEvent, RecommendationStatusEnum,
    UserTrade, UserTradeEvent, UserTradeStatusEnum,
)
from capitalguard.infrastructure.db.repository import (
    RecommendationRepository, UserRepository,
)

ENTRY, STOP, TP1 = "1900", "1850", "1948"
REVISION = "rev-settlement-parity"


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


def _life():
    notices = []
    outbox = SimpleNamespace(enqueue_operation=lambda *a, **k: notices.append(a))
    life = LifecycleService(RecommendationRepository(), notifier=None,
                            outbox_service=outbox)
    life._commit_and_dispatch = AsyncMock()
    life._send_reply = AsyncMock()
    return life


def _native_rec(session, tg_id, ref, *, with_partial=True):
    user = UserRepository(session).find_or_create(
        telegram_id=tg_id, user_type=UserType.ANALYST, first_name="A")
    rec = Recommendation(
        public_ref=ref, analyst_id=user.id, asset="ETHUSDT", side="LONG",
        entry=Decimal(ENTRY), stop_loss=Decimal(STOP), targets=[None],
        status=RecommendationStatusEnum.ACTIVE,
        open_size_percent=Decimal("0.00"),
        native_order_kind="LIMIT", native_acceptance_revision=REVISION,
        profit_stop_active=False, profit_stop_mode="NONE")
    session.add(rec)
    session.flush()
    events = [RecommendationEvent(
        recommendation_id=rec.id, event_type="TP1_HIT",
        event_data={"price": float(TP1), "mode": "NATIVE_LIMIT",
                    "revision": REVISION, "sequence": 7})]
    if with_partial:
        events.append(RecommendationEvent(
            recommendation_id=rec.id, event_type="PARTIAL",
            event_data={"price": float(TP1),
                        "original_close_percent": "99.999",
                        "mode": "NATIVE_LIMIT", "revision": REVISION,
                        "sequence": 7, "target_index": 1}))
    session.add_all(events)
    session.commit()
    return rec


def _final_close(session, rec_id):
    closes = [e for e in session.query(RecommendationEvent).filter(
        RecommendationEvent.recommendation_id == rec_id).order_by(
        RecommendationEvent.id) if e.event_type == "FINAL_CLOSE"]
    assert len(closes) == 1
    return closes[0].event_data


@pytest.mark.asyncio
async def test_native_callback_and_recovery_write_same_settlement_record(
        db_session, monkeypatch):
    callback_rec = _native_rec(db_session, 834001, "REC-EPAR/CALLBACK")
    recovery_rec = _native_rec(db_session, 834002, "REC-EPAR/RECOVERY")
    life = _life()
    monkeypatch.setattr(ls_mod, "session_scope", _scope_for(db_session))

    await life.process_tp_hit_event(callback_rec.id, 1, Decimal(TP1))
    applied = await life._stage_native_ordinary_exits(
        db_session, recovery_rec, REVISION, {},
        "2026-12-24T09:46:00+00:00", "digest", (),
        SimpleNamespace(sequence=0), lambda obs: {}, lambda **kw: [])
    assert applied is True
    db_session.commit()
    db_session.expire_all()

    callback_close = _final_close(db_session, callback_rec.id)
    recovery_close = _final_close(db_session, recovery_rec.id)
    # The recorded 99.999% exit is counted once; no unevidenced 0.001%
    # remainder is appended, in either path.
    assert callback_close == recovery_close
    assert callback_close["original_close_percent"] == "99.999"
    assert callback_close["remaining_close_percent"] == "99.999"
    assert callback_close["reason"] == "PARTIAL_FINAL"
    assert callback_close["result_basis"] == "WEIGHTED_EXITS"
    # Weighted on the recorded share only: (1948-1900)/1900*99.999.
    expected = (Decimal(48) / Decimal(1900) * Decimal("99.999")).quantize(
        Decimal("0.0001"))
    assert Decimal(callback_close["weighted_price_return_pct"]) == expected
    for rec_id in (callback_rec.id, recovery_rec.id):
        fresh = db_session.get(Recommendation, rec_id)
        assert fresh.status == RecommendationStatusEnum.CLOSED
        assert Decimal(str(fresh.exit_price)) == Decimal(TP1)


@pytest.mark.asyncio
async def test_native_paths_agree_without_recorded_partial(
        db_session, monkeypatch):
    """No PARTIAL recorded and no written share ([null]): the hit
    price alone proves no share. Both paths save one explicit
    unproven state, stay ACTIVE and write no FINAL_CLOSE — never an
    arithmetic 100% with a weighted return."""
    callback_rec = _native_rec(db_session, 834003, "REC-EPAR/NOPART-CB",
                               with_partial=False)
    recovery_rec = _native_rec(db_session, 834004, "REC-EPAR/NOPART-REC",
                               with_partial=False)
    life = _life()
    monkeypatch.setattr(ls_mod, "session_scope", _scope_for(db_session))

    await life.process_tp_hit_event(callback_rec.id, 1, Decimal(TP1))
    await life.process_tp_hit_event(callback_rec.id, 1, Decimal(TP1))
    applied = await life._stage_native_ordinary_exits(
        db_session, recovery_rec, REVISION, {},
        "2026-12-24T09:46:00+00:00", "digest", (),
        SimpleNamespace(sequence=0), lambda obs: {}, lambda **kw: [])
    assert applied is True
    db_session.commit()
    db_session.expire_all()

    for rec_id in (callback_rec.id, recovery_rec.id):
        fresh = db_session.get(Recommendation, rec_id)
        assert fresh.status == RecommendationStatusEnum.ACTIVE
        assert fresh.exit_price is None
        types = [e.event_type for e in db_session.query(
            RecommendationEvent).filter(
            RecommendationEvent.recommendation_id == rec_id)]
        assert "FINAL_CLOSE" not in types
        assert types.count("LEGACY_SETTLEMENT_UNPROVEN") == 1


def _follower(session, tg_id, ref, source_id):
    user = UserRepository(session).find_or_create(
        telegram_id=tg_id, user_type=UserType.TRADER, first_name="F")
    trade = UserTrade(
        user_id=user.id, public_ref=ref,
        source_recommendation_id=source_id,
        source_type="TRACKED_RECOMMENDATION",
        asset="ETHUSDT", side="LONG", entry=Decimal(ENTRY),
        stop_loss=Decimal(STOP), targets=[None],
        status=UserTradeStatusEnum.ACTIVATED,
        open_size_percent=Decimal("0.00"), market="Spot",
        activated_at=datetime.now(timezone.utc))
    session.add(trade)
    session.flush()
    session.add(UserTradeEvent(
        user_trade_id=trade.id, event_type="TP1_HIT",
        event_data={"price": TP1, "amount": 99.999, "mode": "NATIVE_LIMIT"}))
    session.commit()
    return trade


@pytest.mark.asyncio
async def test_follower_stuck_paths_write_same_result(db_session):
    """The follower stuck writers (SOURCE_CLOSED deferred and
    SOURCE_PARTIAL) use the same ledger builder: the recorded 99.999%
    final exit counted once, no invented 0.001%."""
    closed_rec = _native_rec(db_session, 834005, "REC-EPAR/FOL-CLOSED")
    partial_rec = _native_rec(db_session, 834006, "REC-EPAR/FOL-PARTIAL")
    closed_follower = _follower(db_session, 834105, "TRD-EPAR/CLOSED",
                                closed_rec.id)
    partial_follower = _follower(db_session, 834106, "TRD-EPAR/PARTIAL",
                                 partial_rec.id)
    life = _life()
    close_data = {"price": TP1, "original_close_percent": "99.999",
                  "mode": "NATIVE_LIMIT", "revision": REVISION}
    await life._sync_tracked_trades_from_recommendation(
        db_session, closed_rec, "SOURCE_CLOSED", close_data,
        mode="NATIVE_LIMIT", defer_index=True)
    await life._sync_tracked_trades_from_recommendation(
        db_session, partial_rec, "SOURCE_PARTIAL", close_data,
        mode="NATIVE_LIMIT", defer_index=True)
    db_session.commit()
    db_session.expire_all()

    closed = db_session.get(UserTrade, closed_follower.id)
    partial = db_session.get(UserTrade, partial_follower.id)
    for trade in (closed, partial):
        assert trade.status == UserTradeStatusEnum.CLOSED
        assert Decimal(str(trade.close_price)) == Decimal(TP1)
        assert trade.pnl_basis == "WEIGHTED_EXITS"
    assert closed.pnl_percentage == partial.pnl_percentage
    expected = (Decimal(48) / Decimal(1900) * Decimal("99.999")).quantize(
        Decimal("0.0001"))
    assert Decimal(str(closed.pnl_percentage)) == expected
