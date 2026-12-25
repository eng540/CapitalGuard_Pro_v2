"""Outputs E legacy blocker: a finer-than-stored written share.

A legacy row written before the 0.01% share-precision refusal (one
99.999% target) promised a 0.001% remainder open in the target notice
and the record, while the transaction stored 0.00 and closed. And a row
already ACTIVE at a stored 0.00 with its final target recorded stayed
ACTIVE forever: the repeat callback returned on the recorded event.

Now the notice/record text is derived from the stored result (or the
promise is withdrawn), and the repeat callback settles the stuck row —
recommendation and personal trade alike — with exactly one final close
and no duplicate target/partial event. A stored declared remainder
(99.95% leaving 0.05%) is untouched.

Prices are realistic for the test day: BTCUSDT 47,762.94 on Binance at
2026-12-24 07:16 UTC (Finnhub snapshot, as in the earlier E fixes);
entry/stop/targets sit around it as a real LONG recommendation would.
"""
import contextlib
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from capitalguard.application.services import lifecycle_service as ls_mod
from capitalguard.application.services.lifecycle_service import (
    FOLLOWER_NOTICES_KEY, LifecycleService,
)
from capitalguard.application.services.recommendation_record import _final_target_note
from capitalguard.domain.entities import UserType
from capitalguard.domain.value_objects import stored_open_after_shares
from capitalguard.infrastructure.db.models import (
    Recommendation, RecommendationEvent, RecommendationStatusEnum,
    UserTrade, UserTradeEvent, UserTradeStatusEnum,
)
from capitalguard.infrastructure.db.repository import (
    RecommendationRepository, UserRepository,
)

ENTRY, STOP, TP1, TP2, TP3 = "47763", "46800", "48600", "49500", "50400"
LEGACY = [{"price": TP1, "close_percent": "99.999"}]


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


def _life(notices, *, sync_followers=True):
    outbox = SimpleNamespace(enqueue_operation=lambda *a, **k: notices.append(
        (a[3] if len(a) > 3 else None, (k.get("payload") or {}).get("text", ""))))
    life = LifecycleService(RecommendationRepository(), notifier=None,
                            outbox_service=outbox)
    if sync_followers:
        life._sync_tracked_trades_from_recommendation = AsyncMock()
    life._commit_and_dispatch = AsyncMock()
    life._send_reply = AsyncMock(
        side_effect=lambda *a, **k: notices.append(("direct", str(a))))
    return life


def _rec(session, tg_id, ref, targets, *, open_size="100"):
    user = UserRepository(session).find_or_create(
        telegram_id=tg_id, user_type=UserType.ANALYST, first_name="A")
    rec = Recommendation(
        public_ref=ref, analyst_id=user.id, asset="BTCUSDT", side="LONG",
        entry=Decimal(ENTRY), stop_loss=Decimal(STOP), targets=targets,
        status=RecommendationStatusEnum.ACTIVE,
        open_size_percent=Decimal(open_size))
    session.add(rec)
    session.commit()
    return user, rec


def _rec_events(session, rec_id):
    return [e.event_type for e in session.query(RecommendationEvent)
            .filter(RecommendationEvent.recommendation_id == rec_id)
            .order_by(RecommendationEvent.id)]


def _trade(session, tg_id, ref, targets, *, open_size="100", **kw):
    user = UserRepository(session).find_or_create(
        telegram_id=tg_id, user_type=UserType.TRADER, first_name="T")
    trade = UserTrade(
        user_id=user.id, public_ref=ref, asset="BTCUSDT", side="LONG",
        entry=Decimal(ENTRY), stop_loss=Decimal(STOP), targets=targets,
        status=UserTradeStatusEnum.ACTIVATED,
        open_size_percent=Decimal(open_size), market="Spot", **kw)
    session.add(trade)
    session.commit()
    return user, trade


def test_stored_result_derivation_matches_the_writers():
    assert stored_open_after_shares(Decimal("100"), [Decimal("99.999")]) == Decimal("0.00")
    assert stored_open_after_shares(
        Decimal("100"), [Decimal("50"), Decimal("49.999")]) == Decimal("0.00")
    assert stored_open_after_shares(
        Decimal("100"), [Decimal("33.333")] * 3) == Decimal("0.01")
    assert stored_open_after_shares(Decimal("100"), [Decimal("99.95")]) == Decimal("0.05")
    assert stored_open_after_shares(Decimal("0.00"), []) == Decimal("0.00")
    assert stored_open_after_shares(None, [Decimal("50")]) is None
    assert stored_open_after_shares(Decimal("100"), ["x"]) is None


def test_record_note_withdraws_unstorable_promise_and_names_stored():
    def note(targets, open_size="100", events=()):
        rec = SimpleNamespace(status="ACTIVE", targets=targets,
                              open_size_percent=Decimal(open_size))
        return _final_target_note(rec, [SimpleNamespace(event_type=e) for e in events])

    legacy = note(LEGACY)
    assert "0.001% لا يبقى مفتوحاً" in legacy
    assert "يبقى مفتوحاً بعد الأهداف" not in legacy
    assert "الحجم المحفوظ عندها 0%" in legacy

    stuck = note(LEGACY, open_size="0.00", events=("TP1_HIT",))
    assert "لا يبقى مفتوحاً" in stuck and "الحجم المحفوظ الآن 0%" in stuck

    stored = note([{"price": TP1, "close_percent": "33.333"},
                   {"price": TP2, "close_percent": "33.333"},
                   {"price": TP3, "close_percent": "33.333"}])
    assert "الباقي المحفوظ 0.01% يبقى مفتوحاً" in stored
    assert "0.001%" not in stored

    declared = note([{"price": TP1, "close_percent": "99.95"}])
    assert "الباقي المعلن 0.05% يبقى مفتوحاً" in declared


@pytest.mark.asyncio
async def test_legacy_99999_final_target_notice_withdraws_promise_and_closes(
        db_session, monkeypatch):
    notices = []
    _user, rec = _rec(db_session, 832001, "REC-ELEG/1", LEGACY)
    life = _life(notices)
    monkeypatch.setattr(ls_mod, "session_scope", _scope_for(db_session))
    await life.process_tp_hit_event(rec.id, 1, Decimal(TP1))
    db_session.expire_all()
    fresh = db_session.get(Recommendation, rec.id)
    events = _rec_events(db_session, rec.id)
    assert events.count("TP1_HIT") == 1 and events.count("PARTIAL") == 1
    assert events.count("FINAL_CLOSE") == 1
    assert fresh.status == RecommendationStatusEnum.CLOSED
    assert Decimal(str(fresh.open_size_percent)) == Decimal("0")
    texts = " ".join(text for _, text in notices)
    assert "0.001% لا تبقى مفتوحة" in texts
    assert "الحجم المحفوظ بعد الهدف 0%" in texts
    assert "تبقى مفتوحة بعد الأهداف" not in texts


@pytest.mark.asyncio
async def test_stuck_active_zero_final_recorded_settles_on_callback(
        db_session, monkeypatch):
    """ACTIVE 0.00 + final TP/PARTIAL recorded: the repeat callback is
    the settlement — one FINAL_CLOSE at the recorded price, the tracked
    follower closed with it, no duplicate target/partial, idempotent."""
    notices = []
    _user, rec = _rec(db_session, 832002, "REC-ELEG/2", LEGACY, open_size="0.00")
    db_session.add_all([
        RecommendationEvent(recommendation_id=rec.id, event_type="TP1_HIT",
                            event_data={"price": float(TP1), "mode": "AUTO"}),
        RecommendationEvent(recommendation_id=rec.id, event_type="PARTIAL",
                            event_data={"price": float(TP1),
                                        "lifecycle_close_percent": 99.999,
                                        "mode": "AUTO"}),
    ])
    follower_user = UserRepository(db_session).find_or_create(
        telegram_id=832102, user_type=UserType.TRADER, first_name="F")
    follower = UserTrade(
        user_id=follower_user.id, public_ref="TRD-ELEG/2",
        source_recommendation_id=rec.id, source_type="TRACKED_RECOMMENDATION",
        asset="BTCUSDT", side="LONG", entry=Decimal(ENTRY),
        stop_loss=Decimal(STOP), targets=LEGACY,
        status=UserTradeStatusEnum.ACTIVATED,
        open_size_percent=Decimal("0.00"), market="Spot",
        activated_at=datetime.now(timezone.utc))
    db_session.add(follower)
    db_session.commit()
    rec_id, follower_id = rec.id, follower.id

    life = _life(notices, sync_followers=False)
    monkeypatch.setattr(ls_mod, "session_scope", _scope_for(db_session))
    # A later callback price never rewrites the recorded target price.
    await life.process_tp_hit_event(rec_id, 1, Decimal("48700"))
    await life.process_tp_hit_event(rec_id, 1, Decimal("48700"))
    db_session.expire_all()
    fresh = db_session.get(Recommendation, rec_id)
    events = _rec_events(db_session, rec_id)
    assert events.count("TP1_HIT") == 1 and events.count("PARTIAL") == 1
    assert events.count("FINAL_CLOSE") == 1
    assert fresh.status == RecommendationStatusEnum.CLOSED
    assert Decimal(str(fresh.open_size_percent)) == Decimal("0")
    assert Decimal(str(fresh.exit_price)) == Decimal(TP1)
    close = db_session.query(RecommendationEvent).filter_by(
        recommendation_id=rec_id, event_type="FINAL_CLOSE").one()
    assert close.event_data["reason"] == "PARTIAL_FINAL"
    texts = " ".join(text for _, text in notices)
    assert "أُغلقت" in texts
    assert "تبقى مفتوحة" not in texts
    fresh_follower = db_session.get(UserTrade, follower_id)
    assert fresh_follower.status == UserTradeStatusEnum.CLOSED
    assert Decimal(str(fresh_follower.open_size_percent)) == Decimal("0")


@pytest.mark.asyncio
async def test_stored_declared_remainder_is_never_settled_away(
        db_session, monkeypatch):
    """Guard: ACTIVE 0.05 with the final target recorded is the declared
    remainder staying open — a repeat callback changes nothing."""
    notices = []
    _user, rec = _rec(db_session, 832003, "REC-ELEG/3",
                      [{"price": TP1, "close_percent": "99.95"}], open_size="0.05")
    db_session.add(RecommendationEvent(
        recommendation_id=rec.id, event_type="TP1_HIT",
        event_data={"price": float(TP1), "mode": "AUTO"}))
    db_session.commit()
    life = _life(notices)
    monkeypatch.setattr(ls_mod, "session_scope", _scope_for(db_session))
    await life.process_tp_hit_event(rec.id, 1, Decimal(TP1))
    db_session.expire_all()
    fresh = db_session.get(Recommendation, rec.id)
    assert fresh.status == RecommendationStatusEnum.ACTIVE
    assert Decimal(str(fresh.open_size_percent)) == Decimal("0.05")
    assert "FINAL_CLOSE" not in _rec_events(db_session, rec.id)


@pytest.mark.asyncio
async def test_stuck_personal_trade_zero_final_recorded_settles(
        db_session, monkeypatch):
    _user, trade = _trade(db_session, 832004, "TRD-ELEG/4", LEGACY,
                          open_size="0.00")
    db_session.add(UserTradeEvent(
        user_trade_id=trade.id, event_type="TP1_HIT",
        event_data={"price": TP1, "amount": 99.999, "mode": "AUTO"}))
    db_session.commit()
    trade_id = trade.id
    life = _life([])
    monkeypatch.setattr(ls_mod, "session_scope", _scope_for(db_session))
    await life.process_user_trade_tp_hit_event(trade_id, 1, Decimal("48700"))
    await life.process_user_trade_tp_hit_event(trade_id, 1, Decimal("48700"))
    staged = db_session.info.get(FOLLOWER_NOTICES_KEY) or []
    assert [notice[1] for notice in staged] == ["🏆 تحقق الهدف الأخير"]
    db_session.expire_all()
    fresh = db_session.get(UserTrade, trade_id)
    events = [e.event_type for e in db_session.query(UserTradeEvent)
              .filter(UserTradeEvent.user_trade_id == trade_id)]
    assert events.count("TP1_HIT") == 1
    assert fresh.status == UserTradeStatusEnum.CLOSED
    assert Decimal(str(fresh.open_size_percent)) == Decimal("0")
    assert Decimal(str(fresh.close_price)) == Decimal(TP1)
    # The recorded 99.999% exit counted once: weighted result, not a
    # double-counted incomplete ledger.
    assert fresh.pnl_basis == "WEIGHTED_EXITS"
    expected = (Decimal(TP1) - Decimal(ENTRY)) / Decimal(ENTRY) * 100
    assert abs(Decimal(str(fresh.pnl_percentage)) - expected) < Decimal("0.01")


@pytest.mark.asyncio
async def test_personal_trade_notice_promises_stored_remainder(
        db_session, monkeypatch):
    """33.333 x3 stores a 0.01% remainder: the final notice promises the
    stored 0.01%, never the written 0.001%, and the row stays open."""
    targets = [{"price": TP1, "close_percent": "33.333"},
               {"price": TP2, "close_percent": "33.333"},
               {"price": TP3, "close_percent": "33.333"}]
    _user, trade = _trade(db_session, 832005, "TRD-ELEG/5", targets)
    trade_id = trade.id
    life = _life([])
    monkeypatch.setattr(ls_mod, "session_scope", _scope_for(db_session))
    for index, price in ((1, TP1), (2, TP2), (3, TP3)):
        await life.process_user_trade_tp_hit_event(trade_id, index, Decimal(price))
    staged = db_session.info.get(FOLLOWER_NOTICES_KEY) or []
    details = " ".join(notice[2] for notice in staged)
    assert "البقية المحفوظة <b>0.01%</b> تبقى مفتوحة" in details
    assert "0.001%" not in details
    db_session.expire_all()
    fresh = db_session.get(UserTrade, trade_id)
    assert fresh.status == UserTradeStatusEnum.ACTIVATED
    assert Decimal(str(fresh.open_size_percent)) == Decimal("0.01")


@pytest.mark.asyncio
async def test_alert_evaluator_drives_stuck_rows_to_settlement():
    """The live evaluator never re-yields a recorded final target, so it
    routes the stuck stored result to the settling callback itself —
    before any stop judgement — and never drives a declared remainder."""
    from capitalguard.application.services.alert_service import AlertService

    calls = []

    async def rec_callback(item_id, index, price, **kw):
        calls.append(("rec", item_id, index, price))

    async def trade_callback(item_id, index, price, **kw):
        calls.append(("trade", item_id, index, price))

    svc = AlertService.__new__(AlertService)
    svc.lifecycle_service = SimpleNamespace(
        process_tp_hit_event=rec_callback,
        process_user_trade_tp_hit_event=trade_callback)
    svc._mutated_keys = set()

    base = {"asset": "BTCUSDT", "side": "LONG", "market": "Spot",
            "entry": Decimal(ENTRY), "stop_loss": Decimal(STOP),
            "targets": [{"price": Decimal(TP1), "close_percent": "99.999"}],
            "processed_events": {"ACTIVATED", "TP1_HIT"}}
    rec_trigger = {**base, "id": 41, "item_type": "recommendation",
                   "status": RecommendationStatusEnum.ACTIVE,
                   "native_order_kind": None,
                   "open_size_percent": Decimal("0.00")}
    # Price far from both stop and target: settlement needs no touch.
    await svc._evaluate_core_triggers(rec_trigger, Decimal("48000"), Decimal("47900"))
    trade_trigger = {**base, "id": 42, "item_type": "user_trade",
                     "status": UserTradeStatusEnum.ACTIVATED,
                     "open_size_percent": Decimal("0.00")}
    await svc._evaluate_core_triggers(trade_trigger, Decimal("48000"), Decimal("47900"))
    assert calls == [("rec", 41, 1, Decimal(TP1)), ("trade", 42, 1, Decimal(TP1))]

    calls.clear()
    declared = {**rec_trigger, "open_size_percent": Decimal("0.05")}
    await svc._evaluate_core_triggers(declared, Decimal("48000"), Decimal("47900"))
    assert calls == []


@pytest.mark.asyncio
async def test_personal_trade_legacy_99999_closes_without_promise(
        db_session, monkeypatch):
    _user, trade = _trade(db_session, 832006, "TRD-ELEG/6", LEGACY)
    trade_id = trade.id
    life = _life([])
    monkeypatch.setattr(ls_mod, "session_scope", _scope_for(db_session))
    await life.process_user_trade_tp_hit_event(trade_id, 1, Decimal(TP1))
    staged = db_session.info.get(FOLLOWER_NOTICES_KEY) or []
    assert [notice[1] for notice in staged] == ["🏆 تحقق الهدف الأخير"]
    assert "تبقى مفتوحة" not in " ".join(notice[2] for notice in staged)
    db_session.expire_all()
    fresh = db_session.get(UserTrade, trade_id)
    assert fresh.status == UserTradeStatusEnum.CLOSED
    assert Decimal(str(fresh.open_size_percent)) == Decimal("0")


def test_advisory_planners_classify_by_stored_result_not_raw_remainder():
    """Rerun/advisory classifiers share the legacy policy: 99.999% stores
    0.00 and is terminal at the final target even on a legacy
    MANUAL_CLOSE_ONLY row; 33.333% x3 stores 0.01, stays declared-open,
    and a later stop still plans (precision never disables the stop)."""
    from datetime import timedelta

    from capitalguard.application.services.alert_service import AlertService
    from capitalguard.application.services.stale_recommendation_closure_service import (
        terminal_replay_plan,
    )

    start = datetime(2026, 12, 24, tzinfo=timezone.utc)

    def candle(minute, *, open_, high, low, close):
        return SimpleNamespace(
            open_time=start + timedelta(minutes=minute), open=Decimal(open_),
            high=Decimal(high), low=Decimal(low), close=Decimal(close))

    def plan(targets, candles):
        alert = AlertService.__new__(AlertService)
        trigger = dict(side="LONG", entry=Decimal(ENTRY), stop_loss=Decimal(STOP),
                       order_type="LIMIT", targets=targets,
                       status=RecommendationStatusEnum.ACTIVE, processed_events=set())
        terms = dict(order_type="LIMIT", stop_loss=STOP,
                     exit_strategy="MANUAL_CLOSE_ONLY", targets=targets,
                     profit_stop_active=False)
        return terminal_replay_plan(alert, trigger, terms, candles, Decimal(100))

    legacy_plan, refusal = plan(
        LEGACY, (candle(0, open_=ENTRY, high=TP1, low="47000", close="48500"),))
    assert refusal is None
    assert [effect[0] for effect in legacy_plan] == ["TARGET", "FINAL_TARGET"]

    thirds = [{"price": TP1, "close_percent": "33.333"},
              {"price": TP2, "close_percent": "33.333"},
              {"price": TP3, "close_percent": "33.333"}]
    open_plan, refusal = plan(thirds, (
        candle(0, open_=ENTRY, high=TP1, low="47000", close="48500"),
        candle(1, open_="48500", high=TP2, low="48000", close="49400"),
        candle(2, open_="49400", high=TP3, low="49000", close="50300"),
    ))
    assert refusal is None and open_plan == ()
    stop_plan, refusal = plan(thirds, (
        candle(0, open_=ENTRY, high=TP1, low="47000", close="48500"),
        candle(1, open_="48500", high=TP2, low="48000", close="49400"),
        candle(2, open_="49400", high=TP3, low="49000", close="50300"),
        candle(3, open_="46700", high="47000", low="46600", close="46750"),
    ))
    assert refusal is None
    assert [effect[0] for effect in stop_plan] == ["TARGET", "TARGET", "TARGET", "STOP"]


def test_personal_retro_classifier_uses_stored_result(db_session):
    """The retro would-close classifier: 99.999% would close (stored
    0.00), 33.333% x3 would not (stored 0.01 declared-open)."""
    at = datetime(2026, 12, 24, tzinfo=timezone.utc)
    legacy = LifecycleService.personal_retro_plan(
        db_session, 999001, 1, at,
        {"status": "ENDED", "reason": "TARGET_REACHED",
         "tp_events": [{"index": 1, "price": Decimal(TP1), "at": at}]},
        [Decimal("99.999")])
    assert legacy["reject"] == "WOULD_CLOSE"
    thirds = LifecycleService.personal_retro_plan(
        db_session, 999002, 1, at,
        {"status": "ENDED", "reason": "TARGET_REACHED",
         "tp_events": [{"index": i, "price": Decimal(p), "at": at}
                       for i, p in ((1, TP1), (2, TP2), (3, TP3))]},
        [Decimal("33.333")] * 3)
    assert thirds["reject"] is None


@pytest.mark.asyncio
async def test_native_ordinary_plan_stop_not_refused_by_legacy_share(
        db_session):
    """The native ordinary exit planner used to refuse the whole plan —
    stop included — for a finer-than-stored share. It now plans the stop
    (and a terminal final target) under the stored-result policy."""
    _user, rec = _rec(db_session, 832007, "REC-ELEG/7", LEGACY)
    rec.native_order_kind = "BREAKOUT"
    rec.profit_stop_active = False
    rec.profit_stop_mode = "NONE"
    db_session.add(RecommendationEvent(
        recommendation_id=rec.id, event_type="ACTIVATED",
        event_data={"revision": "rev-legacy", "mode": "NATIVE_BREAKOUT",
                    "contract_price": ENTRY}))
    db_session.commit()
    life = _life([])
    checkpoint = SimpleNamespace(sequence=0, venue_ts_ms=0, price=Decimal(ENTRY))
    stop_item = SimpleNamespace(
        kind="STOP", target_index=None, written_price=Decimal(STOP),
        observation=SimpleNamespace(sequence=1, venue_ts_ms=1000,
                                    price=Decimal(STOP)))

    def planner(*, points, side, stop, pending_targets):
        if not points or points == (checkpoint,):
            return []
        return [stop_item]

    applied = await life._stage_native_ordinary_exits(
        db_session, rec, "rev-legacy", {}, "2026-12-24T09:00:00+00:00",
        "digest", (stop_item.observation,), checkpoint,
        lambda obs: {"sequence": obs.sequence}, planner)
    assert applied is True
    assert rec.status == RecommendationStatusEnum.CLOSED
    close = db_session.query(RecommendationEvent).filter_by(
        recommendation_id=rec.id, event_type="FINAL_CLOSE").one()
    assert close.event_data["reason"] == "SL_HIT"
    assert Decimal(str(rec.exit_price)) == Decimal(STOP)


@pytest.mark.asyncio
async def test_stuck_settlement_never_invents_exit_price(db_session, monkeypatch):
    """Recorded final target without a recorded price settles at the
    written target level, never at the repeat callback's price."""
    _user, rec = _rec(db_session, 832008, "REC-ELEG/8", LEGACY, open_size="0.00")
    db_session.add_all([
        RecommendationEvent(recommendation_id=rec.id, event_type="TP1_HIT",
                            event_data={"mode": "AUTO"}),
        RecommendationEvent(recommendation_id=rec.id, event_type="PARTIAL",
                            event_data={"price": float(TP1),
                                        "lifecycle_close_percent": 99.999,
                                        "mode": "AUTO"}),
    ])
    db_session.commit()
    life = _life([])
    monkeypatch.setattr(ls_mod, "session_scope", _scope_for(db_session))
    await life.process_tp_hit_event(rec.id, 1, Decimal("49999"))
    db_session.expire_all()
    fresh = db_session.get(Recommendation, rec.id)
    assert fresh.status == RecommendationStatusEnum.CLOSED
    assert Decimal(str(fresh.exit_price)) == Decimal(TP1)
