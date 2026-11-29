"""Prospective paper stop fill: never better than the stop. TP/entry untouched."""
import asyncio
from decimal import Decimal as D

import pytest

from capitalguard.application.services.alert_service import AlertService
from capitalguard.infrastructure.db.models import RecommendationStatusEnum as R

F = AlertService._paper_stop_fill


@pytest.mark.parametrize("side,stop,obs,exp", [
    ("LONG", "100", "95", "95"),    # gap through the stop: worse fill
    ("LONG", "100", "99", "99"),
    ("LONG", "100", "101", "100"),  # wick only, close back above: stop level
    ("LONG", "100", "100", "100"),
    ("SHORT", "100", "105", "105"),
    ("SHORT", "100", "101", "101"),
    ("SHORT", "100", "99", "100"),
    ("SHORT", "100", "100", "100"),
])
def test_fill_never_better_than_stop(side, stop, obs, exp):
    assert F(side, D(stop), D(obs)) == D(exp)


@pytest.mark.parametrize("obs", [None, D("NaN"), D("0"), D("-1"), D("Infinity")])
def test_unusable_observed_falls_back_to_stop(obs):
    assert F("LONG", D("100"), obs) == D("100")
    assert F("SHORT", D("100"), obs) == D("100")


def test_unknown_side_returns_stop():
    assert F(None, D("100"), D("90")) == D("100")


class _Life:
    def __init__(self):
        self.sl = []

    async def process_user_trade_sl_hit_event(self, item_id, price):
        self.sl.append((item_id, price))


def _svc():
    s = AlertService.__new__(AlertService)
    s.lifecycle_service = _Life()
    return s


def _rec(side, entry, sl, tps=()):
    return {"id": 1, "item_type": "recommendation", "status": R.ACTIVE, "side": side,
            "entry": D(entry), "stop_loss": D(sl), "targets": [{"price": t} for t in tps],
            "processed_events": set()}


def test_be_stop_above_market_no_fictitious_win():
    # LONG entry 100, BE stop 100.05; market falls to 99.00 -> fill 99.00 (a loss), not 100.05.
    s = _svc()
    acts = asyncio.run(s._evaluate_core_triggers(_rec("LONG", "100", "100.05"), D("100.4"), D("98.9"), D("99.00")))
    assert [(a.reason, a.price) for a in acts] == [("SL_HIT", D("99.00"))]


def test_wick_through_stop_close_above_fills_at_stop():
    s = _svc()
    acts = asyncio.run(s._evaluate_core_triggers(_rec("LONG", "100", "95"), D("101"), D("94"), D("98")))
    assert acts[0].price == D("95")


def test_short_gap_up_fills_worse():
    s = _svc()
    acts = asyncio.run(s._evaluate_core_triggers(_rec("SHORT", "100", "105"), D("108"), D("100"), D("107")))
    assert acts[0].price == D("107")


def test_missing_close_keeps_stop_level_backward_compatible():
    s = _svc()
    acts = asyncio.run(s._evaluate_core_triggers(_rec("LONG", "100", "95"), D("101"), D("90")))
    assert acts[0].price == D("95")


def test_no_stop_touch_no_close_and_tp_path_unchanged():
    s = _svc()
    acts = asyncio.run(s._evaluate_core_triggers(_rec("LONG", "100", "95"), D("101"), D("96"), D("97")))
    assert acts == []


def test_user_trade_sl_uses_same_fill():
    s = _svc()
    t = {"id": 7, "item_type": "user_trade", "status": __import__("capitalguard.infrastructure.db.models", fromlist=["x"]).UserTradeStatusEnum.ACTIVATED,
         "side": "LONG", "entry": D("100"), "stop_loss": D("95"), "targets": [], "processed_events": set(), "close_fill_ok": True}
    asyncio.run(s._evaluate_core_triggers(t, D("101"), D("90"), D("92")))
    assert s.lifecycle_service.sl == [(7, D("92"))]


# ---- through the real _symbol_worker ingress: payload shapes and sides ----
from capitalguard.infrastructure.db.models import UserTradeStatusEnum as UT


class _WLife:
    def __init__(self):
        self.sl = []

    async def process_user_trade_sl_hit_event(self, item_id, price):
        self.sl.append((item_id, price))


def _worker(trigger, payload):
    from capitalguard.application.strategy.engine import StrategyEngine

    async def go():
        life = _WLife()
        svc = AlertService(life, None, None, StrategyEngine(lifecycle_service=None))
        svc._triggers_lock = asyncio.Lock()
        key = "%s:Futures" % trigger["asset"].upper()
        svc.active_triggers[key] = [trigger]
        got = []

        async def _spy(actions, triggers):
            got.extend(actions)
        svc._dispatch_actions = _spy
        q = asyncio.Queue()
        q.put_nowait(payload)
        task = asyncio.ensure_future(svc._symbol_worker(key, q))
        await asyncio.wait_for(q.join(), 5)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        return life, got
    return asyncio.run(go())


def _t(kind, side, sl):
    base = {"id": 3, "asset": "SOLUSDT", "side": side, "entry": D("100"), "stop_loss": D(sl), "targets": [],
            "processed_events": set(), "market": "Futures"}
    if kind == "rec":
        return {**base, "item_type": "recommendation", "status": R.ACTIVE}
    return {**base, "item_type": "user_trade", "status": UT.ACTIVATED, "close_fill_ok": True}


def _price(kind, life, got):
    return got[0].price if kind == "rec" else life.sl[0][1]


@pytest.mark.parametrize("kind", ["rec", "trade"])
@pytest.mark.parametrize("side,sl,low,high,shape_missing", [
    ("LONG", "95", "90", "101", "dict"),
    ("LONG", "95", "90", "101", "tuple4"),
    ("SHORT", "105", "99", "110", "dict"),
    ("SHORT", "105", "99", "110", "tuple4"),
])
def test_worker_missing_close_falls_back_to_stop_not_manufactured_high(kind, side, sl, low, high, shape_missing):
    payload = ({"symbol": "SOLUSDT", "market": "Futures", "low": low, "high": high} if shape_missing == "dict"
               else ("SOLUSDT", "Futures", low, high))
    life, got = _worker(_t(kind, side, sl), payload)
    assert _price(kind, life, got) == D(sl)


@pytest.mark.parametrize("kind", ["rec", "trade"])
@pytest.mark.parametrize("side,sl,low,high,close,exp", [
    ("LONG", "95", "90", "101", "92", "92"),
    ("LONG", "95", "90", "101", "98", "95"),
    ("SHORT", "105", "99", "110", "108", "108"),
    ("SHORT", "105", "99", "110", "102", "105"),
])
@pytest.mark.parametrize("shape", ["dict", "tuple5"])
def test_worker_real_close_applied_both_shapes_both_sides(kind, side, sl, low, high, close, exp, shape):
    payload = ({"symbol": "SOLUSDT", "market": "Futures", "low": low, "high": high, "close": close} if shape == "dict"
               else ("SOLUSDT", "Futures", low, high, close))
    life, got = _worker(_t(kind, side, sl), payload)
    assert _price(kind, life, got) == D(exp)


# ---- the strategy consumer keeps seeing tick["close"] = high when close is absent ----
def _tick_seen(payload):
    from capitalguard.application.strategy.engine import StrategyEngine
    seen = []

    async def go():
        svc = AlertService(_WLife(), None, None, StrategyEngine(lifecycle_service=None))
        svc._triggers_lock = asyncio.Lock()
        trig = _t("rec", "LONG", "95")
        svc.active_triggers["SOLUSDT:Futures"] = [trig]

        async def _spy(key, triggers, tick):
            seen.append(dict(tick))
            return []
        svc._evaluate_strategy_actions = _spy
        q = asyncio.Queue()
        q.put_nowait(payload)
        task = asyncio.ensure_future(svc._symbol_worker("SOLUSDT:Futures", q))
        await asyncio.wait_for(q.join(), 5)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    asyncio.run(go())
    return seen[0]


@pytest.mark.parametrize("payload,expected_close", [
    ({"symbol": "SOLUSDT", "market": "Futures", "low": "96", "high": "101"}, D("101")),
    (("SOLUSDT", "Futures", "96", "101"), D("101")),
    ({"symbol": "SOLUSDT", "market": "Futures", "low": "96", "high": "101", "close": "99"}, D("99")),
    (("SOLUSDT", "Futures", "96", "101", "99"), D("99")),
])
def test_strategy_tick_close_is_high_when_absent_and_real_close_when_present(payload, expected_close):
    tick = _tick_seen(payload)
    assert tick["close"] == expected_close and tick["high"] == D("101") and tick["low"] == D("96")


def _ut(close_fill_ok):
    t = {"id": 7, "item_type": "user_trade", "status": UT.ACTIVATED, "side": "LONG", "entry": D("100"),
         "stop_loss": D("95"), "targets": [], "processed_events": set()}
    if close_fill_ok is not None:
        t["close_fill_ok"] = close_fill_ok
    return t


@pytest.mark.parametrize("flag,expected", [(True, D("92")), (False, D("95")), (None, D("95"))])
def test_user_trade_close_fill_only_when_futures_venue_flag(flag, expected):
    s = _svc()
    asyncio.run(s._evaluate_core_triggers(_ut(flag), D("101"), D("90"), D("92")))
    assert s.lifecycle_service.sl == [(7, expected)]


def test_user_trade_close_fill_ok_resolution():
    from types import SimpleNamespace as N
    from capitalguard.infrastructure.db.repository import user_trade_close_fill_ok as ok
    assert ok(N(source_recommendation=N(market="Futures"), source_recommendation_id=1, source_type="TRACKED_RECOMMENDATION")) is True
    assert ok(N(source_recommendation=N(market="futures"), source_recommendation_id=1, source_type="TRACKED_RECOMMENDATION")) is True
    assert ok(N(source_recommendation=N(market="Spot"), source_recommendation_id=1, source_type="TRACKED_RECOMMENDATION")) is False
    assert ok(N(source_recommendation=N(market=None), source_recommendation_id=1, source_type="TRACKED_RECOMMENDATION")) is False
    assert ok(N(source_recommendation=N(market="Margin"), source_recommendation_id=1, source_type="TRACKED_RECOMMENDATION")) is False
    assert ok(N(source_recommendation=None, source_recommendation_id=1, source_type="TRACKED_RECOMMENDATION")) is False
    assert ok(N(source_recommendation=None, source_recommendation_id=None, source_type="TRACKED_RECOMMENDATION")) is False
    assert ok(N(source_recommendation=None, source_recommendation_id=None, source_type="FORWARD")) is True  # legacy manual: unverified Futures
    assert ok(N(source_recommendation=None, source_recommendation_id=None, source_type="DIRECT_INPUT")) is True
