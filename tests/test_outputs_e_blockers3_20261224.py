"""Outputs E reviewer-HOLD blockers (2026-12-24, final verdict on 7bbc837f).

1. A declared positive remainder under 0.1% (one written 99.95% target
   leaving 0.05%) was promised open in the signed review and the target
   notice, but every execution path closed it as dust. It must stay open
   through the partial writer, the live final-target fallback, the
   native ordered guard's dust rule, and both restart/reconciliation
   planners — while an unstated share keeps the D close-at-final rule
   and written shares totalling 100 still close.
2. (Web) trader-only record layer — covered in Record.test.tsx.
3. The decision board judged price freshness by the account snapshot's
   wrapper stamp. Core now serves only a venue-timed observed quote per
   position, with that price's own stamp; a fresh wrapper around an old
   price yields no live price at all.

Prices are realistic for the test day: BTCUSDT 47,762.94 on Binance at
2026-12-24 07:16 UTC (Finnhub snapshot, as in the earlier E fixes);
entry/stop/target sit around it as a real LONG recommendation would.
"""
import contextlib
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from capitalguard.application.services import lifecycle_service as ls_mod
from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.domain.entities import UserType
from capitalguard.domain.value_objects import dust_close_applies
from capitalguard.infrastructure.db.models import (
    Recommendation, RecommendationEvent, RecommendationStatusEnum,
    UserTrade, UserTradeStatusEnum,
)
from capitalguard.infrastructure.db.repository import (
    RecommendationRepository, UserRepository,
)

ENTRY, STOP, TP1 = "47763", "46800", "48600"
TINY = [{"price": TP1, "close_percent": "99.95"}]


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


def _life(notices):
    outbox = SimpleNamespace(enqueue_operation=lambda *a, **k: notices.append(
        (a[3] if len(a) > 3 else None, (k.get("payload") or {}).get("text", ""))))
    life = LifecycleService(RecommendationRepository(), notifier=None,
                            outbox_service=outbox)
    life._sync_tracked_trades_from_recommendation = AsyncMock()
    life._commit_and_dispatch = AsyncMock()
    life._send_reply = AsyncMock(
        side_effect=lambda *a, **k: notices.append(("direct", str(a))))
    return life


def _rec(session, tg_id, ref, targets):
    user = UserRepository(session).find_or_create(
        telegram_id=tg_id, user_type=UserType.ANALYST, first_name="A")
    rec = Recommendation(
        public_ref=ref, analyst_id=user.id, asset="BTCUSDT", side="LONG",
        entry=Decimal(ENTRY), stop_loss=Decimal(STOP), targets=targets,
        status=RecommendationStatusEnum.ACTIVE, open_size_percent=Decimal("100"))
    session.add(rec)
    session.commit()
    return user, rec


def test_dust_rule_distinguishes_declared_remainder_from_dust():
    # Declared 0.05% remainder: never dust, however small.
    assert dust_close_applies(Decimal("0.05"), TINY) is False
    assert dust_close_applies(Decimal("0.01"), TINY) is False
    # Written total 100: sub-0.1 residue is arithmetic dust.
    assert dust_close_applies(
        Decimal("0.05"), [{"price": TP1, "close_percent": "100"}]) is True
    # Unstated share: the D rule, not a declared remainder.
    assert dust_close_applies(
        Decimal("0.05"), [{"price": TP1, "close_percent": None}]) is True
    # Fully closed always closes; a real remainder is not dust.
    assert dust_close_applies(Decimal("0"), TINY) is True
    assert dust_close_applies(Decimal("0.1"), TINY) is False
    assert dust_close_applies(Decimal("50"), TINY) is False


@pytest.mark.asyncio
async def test_single_9995_target_leaves_declared_005_open_live(
        db_session, monkeypatch):
    """Partial writer + live final-target fallback in one real drive."""
    notices = []
    _user, rec = _rec(db_session, 831001, "REC-EFIX3/1", TINY)
    life = _life(notices)
    monkeypatch.setattr(ls_mod, "session_scope", _scope_for(db_session))
    await life.process_tp_hit_event(rec.id, 1, Decimal(TP1))
    db_session.expire_all()
    fresh = db_session.get(Recommendation, rec.id)
    events = [e.event_type for e in db_session.query(RecommendationEvent)
              .filter(RecommendationEvent.recommendation_id == rec.id)
              .order_by(RecommendationEvent.id)]
    assert events.count("TP1_HIT") == 1 and events.count("PARTIAL") == 1
    assert "FINAL_CLOSE" not in events
    assert fresh.status == RecommendationStatusEnum.ACTIVE
    assert Decimal(str(fresh.open_size_percent)) == Decimal("0.05")
    texts = " ".join(text for _, text in notices)
    assert "تبقى مفتوحة" in texts


@pytest.mark.asyncio
async def test_partial_writer_alone_keeps_declared_005_open(
        db_session, monkeypatch):
    notices = []
    user, rec = _rec(db_session, 831002, "REC-EFIX3/2", TINY)
    life = _life(notices)
    await life.partial_close_async(
        rec.id, str(user.telegram_user_id), Decimal("99.95"),
        Decimal(TP1), db_session, triggered_by="AUTO")
    db_session.expire_all()
    fresh = db_session.get(Recommendation, rec.id)
    assert fresh.status == RecommendationStatusEnum.ACTIVE
    assert Decimal(str(fresh.open_size_percent)) == Decimal("0.05")


@pytest.mark.asyncio
async def test_single_100_target_still_closes(db_session, monkeypatch):
    notices = []
    _user, rec = _rec(db_session, 831003, "REC-EFIX3/3",
                      [{"price": TP1, "close_percent": "100"}])
    life = _life(notices)
    monkeypatch.setattr(ls_mod, "session_scope", _scope_for(db_session))
    await life.process_tp_hit_event(rec.id, 1, Decimal(TP1))
    db_session.expire_all()
    fresh = db_session.get(Recommendation, rec.id)
    assert fresh.status == RecommendationStatusEnum.CLOSED
    assert Decimal(str(fresh.open_size_percent)) == Decimal("0")


@pytest.mark.asyncio
async def test_personal_trade_9995_target_leaves_005_open(
        db_session, monkeypatch):
    user = UserRepository(db_session).find_or_create(
        telegram_id=831004, user_type=UserType.TRADER, first_name="T")
    trade = UserTrade(
        user_id=user.id, public_ref="TRD-EFIX3/1", asset="BTCUSDT",
        side="LONG", entry=Decimal(ENTRY), stop_loss=Decimal(STOP),
        targets=TINY, status=UserTradeStatusEnum.ACTIVATED,
        open_size_percent=Decimal("100"), market="Spot")
    db_session.add(trade)
    db_session.commit()
    life = _life([])
    monkeypatch.setattr(ls_mod, "session_scope", _scope_for(db_session))
    await life.process_user_trade_tp_hit_event(trade.id, 1, Decimal(TP1))
    db_session.expire_all()
    fresh = db_session.get(UserTrade, trade.id)
    assert fresh.status == UserTradeStatusEnum.ACTIVATED
    assert Decimal(str(fresh.open_size_percent)) == Decimal("0.05")


def test_restart_replay_planner_keeps_declared_005_open():
    from capitalguard.application.services.alert_service import AlertService
    from capitalguard.application.services.historical_market_replay_service import (
        MarketCandle,
    )
    from capitalguard.application.services.stale_recommendation_closure_service import (
        terminal_replay_plan,
    )

    start = datetime(2026, 12, 24, 7, 16, tzinfo=timezone.utc)
    candle = MarketCandle("BTCUSDT", "Spot", start, Decimal(ENTRY),
                          Decimal("48700"), Decimal("47000"),
                          Decimal("48650"), Decimal("1"), "fixture")
    for share, strategy, terminal in (
            ("99.95", "MANUAL_CLOSE_ONLY", False),
            ("100", "CLOSE_AT_FINAL_TP", True)):
        targets = [{"price": TP1, "close_percent": share}]
        trigger = dict(side="LONG", entry=Decimal(ENTRY),
                       stop_loss=Decimal(STOP), order_type="LIMIT",
                       targets=targets, status=RecommendationStatusEnum.ACTIVE,
                       processed_events=set())
        terms = dict(order_type="LIMIT", exit_strategy=strategy,
                     targets=targets, profit_stop_active=False)
        plan, refusal = terminal_replay_plan(
            AlertService.__new__(AlertService), trigger, terms,
            (candle,), Decimal("100"))
        assert refusal is None
        kinds = [effect[0] for effect in plan]
        assert ("FINAL_TARGET" in kinds) is terminal


def test_ordered_spot_planner_keeps_declared_005_open():
    from capitalguard.application.services.alert_service import AlertService
    from capitalguard.application.services.ordered_spot_reconciliation import (
        OrderedSpotUnavailable, SpotPrint, plan_ordered_spot,
    )
    from capitalguard.domain.entities import OrderType

    start = datetime(2026, 12, 24, 7, 16, tzinfo=timezone.utc)
    end = datetime(2026, 12, 25, tzinfo=timezone.utc)

    class Archive:
        def daily(self, symbol, day):
            points = [
                SpotPrint(1, start - timedelta(seconds=1), Decimal(ENTRY)),
                SpotPrint(2, start + timedelta(seconds=1), Decimal("48610")),
            ]
            return "https://archive.invalid/fixture", "a" * 64, iter(points)

    for share, strategy, terminal in (
            ("99.95", "MANUAL_CLOSE_ONLY", False),
            ("100", "CLOSE_AT_FINAL_TP", True)):
        targets = [{"price": TP1, "close_percent": share}]
        trigger = {"status": RecommendationStatusEnum.ACTIVE,
                   "side": "LONG", "entry": Decimal(ENTRY),
                   "stop_loss": Decimal(STOP), "targets": targets,
                   "order_type": OrderType.MARKET, "processed_events": set()}
        terms = {"asset": "BTCUSDT", "market": "Spot",
                 "profit_stop_mode": "NONE", "targets": targets,
                 "exit_strategy": strategy}
        if terminal:
            replay = plan_ordered_spot(
                AlertService.__new__(AlertService), trigger, terms,
                Decimal("100"), start=start, end=end, provider=Archive())
            assert [e.kind for e in replay.effects] == ["TARGET", "FINAL_TARGET"]
        else:
            with pytest.raises(OrderedSpotUnavailable,
                               match="OPEN_NO_TERMINAL_ORDERED_EVIDENCE"):
                plan_ordered_spot(
                    AlertService.__new__(AlertService), trigger, terms,
                    Decimal("100"), start=start, end=end, provider=Archive())


@pytest.mark.asyncio
async def test_trader_read_model_price_carries_its_own_stamp(
        db_session, monkeypatch):
    """Fresh wrapper + old price: no live price. Fresh price: its stamp."""
    from capitalguard.infrastructure.market.card_quotes import CardObservedQuote
    from capitalguard.interfaces.api.routers import webapp

    user = UserRepository(db_session).find_or_create(
        telegram_id=831005, user_type=UserType.TRADER, first_name="T",
        is_active=True)
    position = SimpleNamespace(
        id=1, asset=SimpleNamespace(value="BTCUSDT"),
        side=SimpleNamespace(value="LONG"), market="Spot",
        entry=Decimal(ENTRY), stop_loss=Decimal(STOP),
        targets=SimpleNamespace(values=[SimpleNamespace(
            price=Decimal(TP1), close_percent="99.95")]),
        open_size_percent=Decimal("0.05"), unified_status="ACTIVE",
        is_user_trade=True, public_ref=None, created_at=None,
        profit_stop_mode="NONE", profit_stop_active=False,
        profit_stop_trailing_value=None,
        break_even_after_profit_pct=None, entry_activation_price=None)
    trades = SimpleNamespace(
        get_open_positions_for_user=Mock(return_value=[position]))
    perf = SimpleNamespace(
        get_trader_performance_report=Mock(return_value={}),
        get_trader_funnel_metrics=Mock(return_value={}))
    now = datetime.now(timezone.utc)

    async def read_with_quote(observed_at):
        quote = CardObservedQuote("BTCUSDT", "Spot", "BINANCE_SPOT_AGGTRADE",
                                  Decimal("47762.94"), observed_at)
        prices = SimpleNamespace(
            get_timed_spot_quote=AsyncMock(return_value=quote),
            get_cached_price=AsyncMock(return_value=1.0))
        request = SimpleNamespace(headers={}, app=SimpleNamespace(
            state=SimpleNamespace(services={
                "trade_service": trades, "price_service": prices,
                "performance_service": perf})))
        out = await webapp.get_trader_read_model(user.telegram_user_id, request)
        # The untimed scalar cache never supplies this read.
        prices.get_cached_price.assert_not_awaited()
        return out

    monkeypatch.setattr(webapp, "session_scope", _scope_for(db_session))
    monkeypatch.setattr(webapp, "require_core_service_key", lambda *_: None)

    fresh = await read_with_quote(now)
    row = fresh["portfolio"]["positions"][0]
    assert row["live_price"] == 47762.94
    assert row["live_price_as_of"] == now.isoformat()
    assert row["live_price_source"] == "BINANCE_SPOT_AGGTRADE"

    stale = await read_with_quote(now - timedelta(minutes=10))
    assert stale["as_of"]  # wrapper stamp is fresh…
    row = stale["portfolio"]["positions"][0]
    assert row["live_price"] is None  # …but the old price is unavailable
    assert row["live_price_as_of"] is None
    assert row["live_price_source"] is None


def test_personal_retro_plan_declared_005_is_not_an_end(db_session):
    """Guard path: final target reached with a declared 0.05% remainder
    is an open card, not ENDED/WOULD_CLOSE; total-100 still rejects."""
    at = datetime(2026, 12, 24, 7, 30, tzinfo=timezone.utc)
    verdict = {"status": "ENDED", "reason": "TARGET_REACHED",
               "price": Decimal(TP1), "at": at,
               "activated": {"at": at, "price": Decimal(ENTRY)},
               "tp_events": [{"index": 1, "price": Decimal(TP1), "at": at}]}
    end = datetime(2026, 12, 24, 8, tzinfo=timezone.utc)
    plan = LifecycleService.personal_retro_plan(
        db_session, 999001, 1, end, verdict, [Decimal("99.95")])
    assert plan["reject"] is None and len(plan["tps"]) == 1
    plan = LifecycleService.personal_retro_plan(
        db_session, 999001, 1, end, verdict, [Decimal("100")])
    assert plan["reject"] == "ENDED"


def test_alert_record_layer_names_recipient_authorized_layer(db_session):
    from capitalguard.application.services.personal_alert_receipts import (
        read_personal_alert_receipts,
    )
    from capitalguard.infrastructure.db.models import PublicationDelivery

    analyst, rec = _rec(db_session, 831006, "REC-EFIX3/6", TINY)
    trader = UserRepository(db_session).find_or_create(
        telegram_id=831007, user_type=UserType.TRADER, first_name="T")
    db_session.add(UserTrade(
        user_id=trader.id, source_recommendation_id=rec.id,
        public_ref="TRD-EFIX3/6", tracking_kind="PERSONAL", asset="BTCUSDT",
        side="LONG", entry=Decimal(ENTRY), stop_loss=Decimal(STOP),
        targets=TINY, status=UserTradeStatusEnum.ACTIVATED,
        open_size_percent=Decimal("0.05"), market="Spot"))
    for index, recipient in enumerate((831007, 831006)):
        db_session.add(PublicationDelivery(
            recommendation_id=rec.id, telegram_channel_id=recipient,
            operation="FOLLOWER_NOTICE", status="SENT",
            idempotency_key=f"e:layer:{index}",
            payload_json={"text": "✅ TP1 تحقّق الهدف"}))
    db_session.commit()
    trader_items = read_personal_alert_receipts(db_session, trader)["items"]
    assert trader_items[0]["record_layer"] == "trader"
    analyst_items = read_personal_alert_receipts(db_session, analyst)["items"]
    assert analyst_items[0]["record_layer"] == "analyst"


def test_record_share_declares_005_exactly():
    from capitalguard.application.services.recommendation_record import _share
    assert _share("0.05") == "0.05%"
    assert _share(Decimal("99.95")) == "99.95%"
    assert _share("75.00") == "75%"
