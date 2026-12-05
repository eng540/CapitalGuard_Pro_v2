"""Scenario journeys on real PostgreSQL through the real AlertService worker and LifecycleService.

Everything is an isolated, clearly synthetic paper trade (asset prefix TEST, telegram ids 9000xxx) in a disposable
cg_test* database. Nothing reaches Telegram or an exchange: the notifier is a recording fake and candles are injected
by the test (they are NOT live market data). Assertions pin what the code does today; where the policy is an open
owner decision (D1 entry rule, D2 PnL definition, F-51) the test records the observed value without calling it right.
"""
import asyncio
from contextlib import contextmanager
from decimal import Decimal
from types import SimpleNamespace

import pytest

from tests.test_pg_locking import engine, factory, pytestmark  # noqa: F401

LC = "capitalguard.application.services.lifecycle_service"
AL = "capitalguard.application.services.alert_service"
D = Decimal


class _Harness:
    def __init__(self, factory, monkeypatch):
        from capitalguard.application.services.alert_service import AlertService
        from capitalguard.application.services.lifecycle_service import LifecycleService
        from capitalguard.application.strategy.engine import StrategyEngine
        from capitalguard.infrastructure.db.repository import RecommendationRepository

        self.factory = factory
        self.sent = []
        self.rebuilds = 0

        @contextmanager
        def scope():
            s = factory()
            try:
                yield s
                s.commit()
            except Exception:
                s.rollback()
                raise
            finally:
                s.close()

        monkeypatch.setattr(f"{LC}.session_scope", scope)
        monkeypatch.setattr(f"{AL}.session_scope", scope)
        self.life = LifecycleService(repo=SimpleNamespace(), notifier=SimpleNamespace())
        engine_ = StrategyEngine(lifecycle_service=self.life)
        self.alert = AlertService(self.life, None, RecommendationRepository(), engine_)
        self.alert._triggers_lock = asyncio.Lock()
        self.life.alert_service = self.alert

        class _SafePrice:  # fresh safe-side price for the BE guard (entry 100 LONG scenarios)
            async def get_binance_live_price(self, symbol, market="Futures"):
                return 105.0
        self.alert.price_service = _SafePrice()
        outer = self

        async def fake_send(user, text):
            outer.sent.append(text)

        monkeypatch.setattr(self.life, "_send_private_to_user", fake_send)

        def sched():
            outer.rebuilds += 1
            return True

        monkeypatch.setattr(self.alert, "schedule_rebuild_index", sched)
        monkeypatch.setattr(self.alert, "schedule_add_trigger_data", lambda d: True)

    def seed(self, asset="TESTBTCUSDT", side="LONG", entry="100", sl="90", targets=None, status="ACTIVATED", tg=9000001, ref="TRD-TESTSCEN000000000000001"):
        from capitalguard.infrastructure.db.models import User, UserTrade, UserTradeStatusEnum

        s = self.factory()
        u = s.query(User).filter_by(telegram_user_id=tg).first()
        if not u:
            u = User(telegram_user_id=tg, user_type="TRADER", is_active=True)
            s.add(u)
            s.flush()
        t = UserTrade(user_id=u.id, asset=asset, side=side, entry=D(entry), stop_loss=D(sl),
                      targets=targets if targets is not None else [{"price": "110", "close_percent": 50}, {"price": "120", "close_percent": 50}],
                      status=UserTradeStatusEnum[status], public_ref=ref, open_size_percent=D("100"),
                      source_type="MANUAL")
        s.add(t)
        s.commit()
        out = t.id
        s.close()
        return out

    def state(self, trade_id):
        from capitalguard.infrastructure.db.models import UserTrade, UserTradeEvent

        s = self.factory()
        try:
            t = s.query(UserTrade).get(trade_id)
            ev = [e.event_type for e in s.query(UserTradeEvent).filter_by(user_trade_id=trade_id).order_by(UserTradeEvent.id)]
            return {"status": t.status.value, "open": str(t.open_size_percent), "close_price": None if t.close_price is None else str(t.close_price),
                    "pnl": None if t.pnl_percentage is None else str(t.pnl_percentage), "events": ev, "sl": str(t.stop_loss)}
        finally:
            s.close()

    def tick(self, asset, low, high, close=None, market="Futures"):
        """Feed one candle through the real worker; rebuild the index first (as the periodic sync would)."""
        async def go():
            await self.alert.build_triggers_index()
            q = asyncio.Queue()
            q.put_nowait({"symbol": asset, "market": market, "low": str(low), "high": str(high), "close": str(close or high)})
            task = asyncio.ensure_future(self.alert._symbol_worker(f"{asset}:{market}", q))
            try:
                await asyncio.wait_for(q.join(), 10)
            except asyncio.TimeoutError:
                pass
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        asyncio.run(go())


@pytest.fixture
def h(factory, monkeypatch):
    return _Harness(factory, monkeypatch)



def _ref(n):
    return f"TRD-TESTSCEN{n:020d}"


def _cmd(h, fn):
    s = h.factory()
    try:
        r = asyncio.run(fn(s))
        s.commit()
        return r
    finally:
        s.close()


TG = "9000001"
LADDER = [{"price": "110", "close_percent": 50}, {"price": "120", "close_percent": 50}]


def test_01_long_ladder_to_final_target_closes_and_clears_triggers(h):
    t = h.seed(ref=_ref(1))
    h.tick("TESTBTCUSDT", 101, 105)
    assert h.state(t)["events"] == []
    h.tick("TESTBTCUSDT", 104, 111)
    st = h.state(t)
    assert st["status"] == "ACTIVATED" and st["open"] == "50.00" and st["events"] == ["TP1_HIT"]
    h.tick("TESTBTCUSDT", 108, 121)
    st = h.state(t)
    assert st["status"] == "CLOSED" and st["open"] == "0.00" and st["events"] == ["TP1_HIT", "TP2_HIT"]
    # D2 option A (20261204): pnl is volume weighted (15%); the last exit (120 vs 100 = 20%) is its own column.
    assert st["pnl"] == "15.0000" and st["close_price"] == "120.00000000"
    h.tick("TESTBTCUSDT", 50, 200)  # closed trade: nothing may change
    assert h.state(t) == st


def test_02_short_partial_profit_then_stop_closes_remainder(h):
    t = h.seed(side="SHORT", entry="100", sl="110", targets=[{"price": "90", "close_percent": 50}, {"price": "80", "close_percent": 50}], ref=_ref(2))
    h.tick("TESTBTCUSDT", 89, 95)
    assert h.state(t)["events"] == ["TP1_HIT"] and h.state(t)["open"] == "50.00"
    h.tick("TESTBTCUSDT", 95, 111)
    st = h.state(t)
    assert st["status"] == "CLOSED" and st["events"] == ["TP1_HIT", "SL_HIT"]
    # Prospective fill guard: candle closes at 111 beyond the 110 stop, so the SHORT fill is max(stop, observed)=111.
    # D2 option A: 0.5*10 + 0.5*(-11) = -0.5 weighted; the last exit alone (-11) is its own column.
    assert st["pnl"] == "-0.5000"


def test_03_long_stop_loss_hit(h):
    t = h.seed(ref=_ref(3))
    h.tick("TESTBTCUSDT", 89, 95)
    st = h.state(t)
    assert st["status"] == "CLOSED" and st["events"] == ["SL_HIT"] and st["pnl"] == "-10.0000" and st["close_price"] == "90.00000000"


def test_04_pending_entry_activates_only_when_touched(h):
    t = h.seed(status="PENDING_ACTIVATION", ref=_ref(4), asset="TESTETHUSDT")
    h.tick("TESTETHUSDT", 101, 105)
    assert h.state(t)["status"] == "PENDING_ACTIVATION" and h.state(t)["events"] == []
    h.tick("TESTETHUSDT", 99, 105)  # OBSERVED, D1 open: a touch (low <= entry) activates a LONG
    assert h.state(t)["status"] == "ACTIVATED" and h.state(t)["events"] == ["ACTIVATED"]


def test_05_gap_candle_crossing_both_targets_records_both_in_order(h):
    t = h.seed(ref=_ref(5), asset="TESTSOLUSDT")
    h.tick("TESTSOLUSDT", 101, 125)
    st = h.state(t)
    assert st["events"] == ["TP1_HIT", "TP2_HIT"] and st["status"] == "CLOSED"


def test_06_same_candle_touching_stop_and_target_resolves_to_the_stop(h):
    t = h.seed(ref=_ref(6), asset="TESTXRPUSDT")
    h.tick("TESTXRPUSDT", 85, 115)  # OBSERVED: conservative, stop wins, no TP event recorded
    st = h.state(t)
    assert st["status"] == "CLOSED" and st["events"] == ["SL_HIT"]


def test_07_duplicate_delivery_of_the_same_candle_records_one_event(h):
    t = h.seed(ref=_ref(7), asset="TESTADAUSDT")
    h.tick("TESTADAUSDT", 104, 111)
    h.tick("TESTADAUSDT", 104, 111)
    assert h.state(t)["events"] == ["TP1_HIT"] and h.state(t)["open"] == "50.00"


def test_08_manual_partial_then_target_then_breakeven_then_stop_at_entry(h):
    A = "TESTLTCUSDT"
    t = h.seed(asset=A, ref=_ref(8), targets=[{"price": "110", "close_percent": 40}, {"price": "120", "close_percent": 60}])
    _cmd(h, lambda s: h.life.partial_close_user_trade_async(TG, t, D("30"), D("105"), s))
    assert h.state(t)["open"] == "70.00" and h.state(t)["events"] == ["MANUAL_PARTIAL_CLOSE"]
    h.tick(A, 104, 111)
    assert h.state(t)["open"] == "30.00" and h.state(t)["events"][-1] == "TP1_HIT"
    _cmd(h, lambda s: h.life.move_user_trade_stop_to_breakeven_async(TG, t, s))
    assert h.state(t)["sl"] == "100.00000000"
    h.tick(A, 99, 105)
    st = h.state(t)
    assert st["status"] == "CLOSED" and st["events"][-1] == "SL_HIT" and st["close_price"] == "100.00000000"
    # D2 option A: 30%@105 (+5) + 40%@110 (+10) + 30%@100 (0) = 5.5 weighted, no longer the last exit's 0.
    assert st["pnl"] == "5.5000"


def test_09_cancelled_pending_trade_is_never_activated_by_a_later_touch(h):
    t = h.seed(asset="TESTDOTUSDT", ref=_ref(9), status="PENDING_ACTIVATION")
    _cmd(h, lambda s: h.life.cancel_pending_user_trade_async(TG, t, s))
    assert h.state(t)["status"] == "CANCELLED"
    h.tick("TESTDOTUSDT", 99, 105)
    assert h.state(t)["status"] == "CANCELLED" and h.state(t)["events"] == ["PENDING_CANCELLED"]


def test_10_bad_trigger_price_is_refused_before_any_write(h):
    t = h.seed(asset="TESTAVAXUSDT", ref=_ref(10))
    for bad in (D("0"), D("-5"), D("NaN")):
        with pytest.raises(ValueError):
            asyncio.run(h.life.process_user_trade_tp_hit_event(t, 1, bad))
    assert h.state(t)["events"] == [] and h.state(t)["open"] == "100.00"


def test_11_private_notification_outage_does_not_lose_or_duplicate_the_state_change(h):
    t = h.seed(asset="TESTLINKUSDT", ref=_ref(11))

    async def down(user, text):
        raise RuntimeError("telegram unreachable")

    h.life._send_private_to_user = down
    h.tick("TESTLINKUSDT", 104, 111)
    assert h.state(t)["events"] == ["TP1_HIT"] and h.state(t)["open"] == "50.00"
    h.tick("TESTLINKUSDT", 104, 111)  # the next tick must not re-record it
    assert h.state(t)["events"] == ["TP1_HIT"]


def test_12_price_feed_outage_then_recovery_catches_up_from_one_wide_candle(h):
    t = h.seed(asset="TESTNEARUSDT", ref=_ref(12))
    # no ticks at all during the outage: nothing may change
    assert h.state(t)["events"] == [] and h.state(t)["status"] == "ACTIVATED"
    h.tick("TESTNEARUSDT", 100, 121)  # first candle after recovery spans both targets
    assert h.state(t)["events"] == ["TP1_HIT", "TP2_HIT"] and h.state(t)["status"] == "CLOSED"


def test_13_mixed_assets_and_sides_progress_independently(h):
    btc = h.seed(asset="TESTBTC2USDT", ref=_ref(13))
    eth = h.seed(asset="TESTETH2USDT", side="SHORT", entry="100", sl="110", targets=[{"price": "90", "close_percent": 100}], ref=_ref(14))
    sol = h.seed(asset="TESTSOL2USDT", status="PENDING_ACTIVATION", ref=_ref(15))
    h.tick("TESTBTC2USDT", 104, 111)
    assert h.state(btc)["events"] == ["TP1_HIT"] and h.state(eth)["events"] == [] and h.state(sol)["status"] == "PENDING_ACTIVATION"
    h.tick("TESTETH2USDT", 89, 95)
    assert h.state(eth)["status"] == "CLOSED" and h.state(btc)["events"] == ["TP1_HIT"]
    h.tick("TESTSOL2USDT", 99, 104)
    assert h.state(sol)["status"] == "ACTIVATED" and h.state(btc)["status"] == "ACTIVATED"


def test_14_other_users_trade_on_same_asset_is_isolated_from_manual_commands(h):
    mine = h.seed(asset="TESTBNBUSDT", ref=_ref(16), tg=9000001)
    other = h.seed(asset="TESTBNBUSDT", ref=_ref(17), tg=9000002)
    with pytest.raises(ValueError):
        _cmd(h, lambda s: h.life.partial_close_user_trade_async("9000002", mine, D("10"), D("105"), s))
    assert h.state(mine)["events"] == [] and h.state(other)["events"] == []


def test_15_service_level_duplicate_and_closed_trade_events_are_noops(h):
    """Direct service calls (a stale queued event, a retry): idempotent per target and inert once closed."""
    t = h.seed(asset="TESTATOMUSDT", ref=_ref(18))
    asyncio.run(h.life.process_user_trade_tp_hit_event(t, 1, D("110")))
    asyncio.run(h.life.process_user_trade_tp_hit_event(t, 1, D("110")))
    assert h.state(t)["events"] == ["TP1_HIT"] and h.state(t)["open"] == "50.00"
    asyncio.run(h.life.process_user_trade_sl_hit_event(t, D("90")))
    closed = h.state(t)
    assert closed["status"] == "CLOSED"
    asyncio.run(h.life.process_user_trade_tp_hit_event(t, 2, D("120")))
    asyncio.run(h.life.process_user_trade_sl_hit_event(t, D("90")))
    assert h.state(t) == closed
