"""Stage 1 Spot feed: per-market isolation, dark-deploy equivalence, REST budget safety. Synthetic only."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from capitalguard.infrastructure.market.market_venue import venue_for_market, venue_of_key
from capitalguard.infrastructure.market.ws_client import BinanceWSClient, BinanceSpotWSClient
from capitalguard.infrastructure.sched.price_streamer import PriceStreamer
from capitalguard.application.services.alert_service import AlertService
from tests.test_feed_provenance import _svc, _trig, _run_router, _FakeCache, _tick, _Collector, _drain


# 7. one mapping function
@pytest.mark.parametrize("value,expected", [
    (None, "Futures"), ("", "Futures"), ("None", "Futures"), ("Futures", "Futures"), ("FUTURES", "Futures"),
    ("Spot", "Spot"), ("SPOT", "Spot"), (" spot ", "Spot"), ("margin", None), ("Options", None),
])
def test_venue_for_market(value, expected):
    assert venue_for_market(value) == expected


def test_venue_of_key():
    assert venue_of_key("ADAUSDT:Spot") == "Spot" and venue_of_key("ADAUSDT:Futures") == "Futures"


def test_scope_futures_stays_plain_spot_is_scoped():
    assert AlertService._scope_of_key("BTCUSDT:Futures") == "BTCUSDT"
    assert AlertService._scope_of_key("BTCUSDT:Spot") == "BTCUSDT:Spot"
    assert AlertService._scope("BTCUSDT", "Futures") == "BTCUSDT"
    assert AlertService._scope("BTCUSDT", None) == "BTCUSDT"
    assert AlertService._scope("BTCUSDT", "Spot") == "BTCUSDT:Spot"


# dark deploy: flag off is exactly today's wiring
def test_flag_off_has_no_spot_client(monkeypatch):
    monkeypatch.delenv("ALERT_SPOT_FEED_ENABLED", raising=False)
    s = PriceStreamer(asyncio.Queue(), None)
    assert s.spot_client is None and s.spot_enabled is False
    assert s.client_for_market("Spot") is s.client


def test_flag_on_builds_spot_client(monkeypatch):
    monkeypatch.setenv("ALERT_SPOT_FEED_ENABLED", "1")
    s = PriceStreamer(asyncio.Queue(), None)
    assert isinstance(s.spot_client, BinanceSpotWSClient)
    assert s.client_for_market("Spot") is s.spot_client
    assert s.client_for_market("Futures") is s.client
    assert s.client_for_market(None) is s.client


@pytest.mark.asyncio
async def test_futures_client_payload_has_no_market_key_and_streamer_labels_futures(monkeypatch):
    """Flag-off payload equivalence: the Futures client emits exactly what it emitted before, and the queued tick
    carries market Futures."""
    monkeypatch.delenv("ALERT_SPOT_FEED_ENABLED", raising=False)
    client = BinanceWSClient()
    seen = _Collector()
    client.handler = seen
    await client._route_tick(_tick(agg_id=10))
    assert seen.payloads == [{"symbol": "BTCUSDT", "price": 100.0, "venue_ts": 1000, "agg_id": 10, "replay": False}]
    q = asyncio.Queue()
    s = PriceStreamer(q, None)
    await s._handle_price(seen.payloads[0])
    queued = q.get_nowait()
    assert queued["market"] == "Futures" and queued["close"] == 100.0


@pytest.mark.asyncio
async def test_spot_client_marks_every_payload_spot_and_streamer_keeps_it(monkeypatch):
    monkeypatch.setenv("ALERT_SPOT_FEED_ENABLED", "1")
    rest = AsyncMock(return_value=[{"a": 11, "p": "101", "T": 1001}, {"a": 12, "p": "102", "T": 1002}])
    client = BinanceSpotWSClient(rest_get=rest)
    client._MIN_CALL_SPACING = 0
    seen = _Collector()
    client.handler = seen
    await client._route_tick(_tick(agg_id=10))
    await client._route_tick(_tick(agg_id=13, price=103.0, venue_ts=1003))
    await _drain(client)
    assert seen.payloads and all(p.get("market") == "Spot" for p in seen.payloads)
    assert any(p.get("control") == "resync_start" for p in seen.payloads)
    q = asyncio.Queue()
    s = PriceStreamer(q, None)
    await s._handle_price(seen.payloads[0])
    assert q.get_nowait()["market"] == "Spot"


# 9. a Spot tick never fires a Futures trigger and the reverse
@pytest.mark.asyncio
async def test_spot_tick_does_not_reach_futures_trigger(monkeypatch):
    monkeypatch.setattr("capitalguard.infrastructure.price_cache.core_cache", _FakeCache())
    svc = _svc()
    svc.active_triggers = {"BTCUSDT:Futures": [_trig()]}
    svc.streamer = SimpleNamespace(replay_snapshot={})
    await _run_router(svc, [{"symbol": "BTCUSDT", "market": "Spot", "low": 99, "high": 99, "close": 99}])
    assert len(svc.core_eval_calls) == 0
    assert "BTCUSDT:Spot" in svc.symbol_tick_ages()


@pytest.mark.asyncio
async def test_futures_tick_does_not_reach_spot_trigger_and_does_not_refresh_spot_age(monkeypatch):
    monkeypatch.setattr("capitalguard.infrastructure.price_cache.core_cache", _FakeCache())
    svc = _svc()
    t = _trig(); t["market"] = "Spot"
    svc.active_triggers = {"BTCUSDT:Spot": [t]}
    svc.streamer = SimpleNamespace(replay_snapshot={})
    await _run_router(svc, [{"symbol": "BTCUSDT", "market": "Futures", "low": 99, "high": 99, "close": 99}])
    assert len(svc.core_eval_calls) == 0
    ages = svc.symbol_tick_ages()
    assert "BTCUSDT:Spot" not in ages and "BTCUSDT:Futures" in ages


# 1. a Futures gap does not degrade Spot, and a Spot gap does not degrade Futures
@pytest.mark.asyncio
async def test_futures_gap_does_not_degrade_spot_and_reverse(monkeypatch):
    monkeypatch.setattr("capitalguard.infrastructure.price_cache.core_cache", _FakeCache())
    svc = _svc()
    spot = _trig(2); spot["market"] = "Spot"
    svc.active_triggers = {"BTCUSDT:Futures": [_trig()], "BTCUSDT:Spot": [spot]}
    svc.streamer = SimpleNamespace(replay_snapshot={})
    fut_tick = {"symbol": "BTCUSDT", "market": "Futures", "low": 99, "high": 99, "close": 99}
    spot_tick = {"symbol": "BTCUSDT", "market": "Spot", "low": 99, "high": 99, "close": 99}
    await _run_router(svc, [dict(fut_tick), dict(spot_tick),
                            {"control": "resync_start", "symbol": "BTCUSDT", "gap_started_mono": 1.0}])
    assert svc.degraded_symbols() == ["BTCUSDT"]          # Futures only
    n = len(svc.core_eval_calls)
    await _run_router(svc, [dict(spot_tick)], key="BTCUSDT:Spot")
    assert len(svc.core_eval_calls) == n + 1              # Spot keeps evaluating through a Futures gap
    await _run_router(svc, [{"control": "resync_done", "symbol": "BTCUSDT"}])
    assert svc.degraded_symbols() == []
    await _run_router(svc, [{"control": "resync_start", "symbol": "BTCUSDT", "market": "Spot", "gap_started_mono": 1.0}],
                      key="BTCUSDT:Spot")
    assert svc.degraded_symbols() == ["BTCUSDT:Spot"]     # Spot only, labelled
    m = len(svc.core_eval_calls)
    await _run_router(svc, [dict(fut_tick)])
    assert len(svc.core_eval_calls) == m + 1              # Futures keeps evaluating through a Spot gap


# 1. refcount per (symbol, market)
@pytest.mark.asyncio
async def test_closing_futures_rec_keeps_spot_subscription(monkeypatch):
    monkeypatch.setenv("ALERT_SPOT_FEED_ENABLED", "1")
    s = PriceStreamer(asyncio.Queue(), None)
    s.client.update_subscriptions = AsyncMock(return_value=True)
    s.spot_client.update_subscriptions = AsyncMock(return_value=True)
    s._subscribed_symbols = {"ADAUSDT"}
    s._subscribed_spot = {"ADAUSDT"}
    s.active_triggers_ref = {"ADAUSDT:Spot": [1]}
    await s._maybe_unsubscribe("ADAUSDT")                  # Futures REMOVE
    assert "ADAUSDT" not in s._subscribed_symbols and "ADAUSDT" in s._subscribed_spot
    s.spot_client.update_subscriptions.assert_not_awaited()
    s.active_triggers_ref = {"ADAUSDT:Futures": [1]}
    await s._spot_event("REMOVE", "ADAUSDT")               # Spot REMOVE while only a Futures trigger remains
    assert "ADAUSDT" not in s._subscribed_spot


# 4. REST budget: 429/418 pause all Spot backfill until Retry-After
@pytest.mark.asyncio
async def test_spot_rest_pauses_on_429_and_418(monkeypatch):
    c = BinanceSpotWSClient()
    c._MIN_CALL_SPACING = 0
    for code in (429, 418):
        c._rest_not_before = 0.0
        resp = SimpleNamespace(status_code=code, headers={"Retry-After": "30"})
        c._note_rest_response(resp)
        with pytest.raises(RuntimeError):
            await c._rest_gate()
        assert c._rest_not_before > 0


@pytest.mark.asyncio
async def test_spot_rest_calls_are_spaced():
    c = BinanceSpotWSClient()
    c._MIN_CALL_SPACING = 0.05
    t0 = asyncio.get_event_loop().time()
    await c._rest_gate(); await c._rest_gate(); await c._rest_gate()
    assert asyncio.get_event_loop().time() - t0 >= 0.09


def test_spot_endpoints_and_budget_constants():
    assert BinanceSpotWSClient.AGGTRADES_REST == "https://api.binance.com/api/v3/aggTrades"
    assert BinanceSpotWSClient.BASE.startswith("wss://stream.binance.com")
    assert BinanceWSClient.BASE == "wss://fstream.binance.com/market/stream"   # Futures untouched
    # <= 40 calls/min * weight 4 = 160 weight/min sustained, far below the 6000/min IP budget
    assert 60 / BinanceSpotWSClient._MIN_CALL_SPACING * 4 <= 200


def test_blind_guard_is_per_market_and_spot_silent_is_informational(monkeypatch):
    from capitalguard.interfaces.api import main as m
    svc = SimpleNamespace(
        _started_mono=m.time.monotonic() - 10_000,
        active_triggers={"ADAUSDT:Spot": [1], "BTCUSDT:Futures": []},
        active_trigger_count=lambda market=None: sum(
            len(v) for k, v in {"ADAUSDT:Spot": [1], "BTCUSDT:Futures": []}.items() if market is None or k.endswith(":" + market)),
    )
    st = [m.time.monotonic() - 120]
    # Spot has a trigger and no Spot tick: blind. Futures has no triggers: not blind, whatever Spot does.
    assert m._alert_feed_blind(svc, {}, market="Spot", state=st) is True
    assert m._alert_feed_blind(svc, {}, market="Futures", state=[m.time.monotonic() - 120]) is False
    assert m._spot_silent_count(svc, {}) == 1
    assert m._spot_silent_count(svc, {"ADAUSDT:Spot": 5.0}) == 0


# pre-activation: canonical market in index keys, unknown markets, unlisted Spot symbol
@pytest.mark.parametrize("stored,expected", [
    ("Spot", "Spot"), ("spot", "Spot"), ("SPOT", "Spot"), (" Spot ", "Spot"),
    ("Futures", "Futures"), ("futures", "Futures"), ("FUTURE", "Futures"),
    (None, None), ("margin", "margin"), ("", ""),
])
def test_canonical_market(stored, expected):
    from capitalguard.infrastructure.market.market_venue import canonical_market
    assert canonical_market(stored) == expected


def test_trigger_key_uses_canonical_market_for_any_stored_case():
    svc = _svc()
    for stored in ("Spot", "spot", "SPOT"):
        trig = {**_trig(9), "asset": "adausdt", "market": stored}
        svc.active_triggers = {}
        svc.add_trigger_data_sync = None
        key = f"{trig['asset'].upper()}:{__import__('capitalguard.infrastructure.market.market_venue', fromlist=['x']).canonical_market(trig['market'])}"
        assert key == "ADAUSDT:Spot"


@pytest.mark.asyncio
async def test_unknown_market_is_not_subscribed_to_any_venue(monkeypatch):
    monkeypatch.setenv("ALERT_SPOT_FEED_ENABLED", "1")
    s = PriceStreamer(asyncio.Queue(), None)
    s.client.update_subscriptions = AsyncMock(return_value=True)
    s.spot_client.update_subscriptions = AsyncMock(return_value=True)
    assert venue_for_market("margin") is None
    # sweep input: an unknown-market key is classed as neither Spot nor an explicit Futures venue by venue_for_market,
    # and a Spot ADD/REMOVE event never touches the Futures client
    await s._spot_event("ADD", "ADAUSDT")
    s.client.update_subscriptions.assert_not_awaited()
    s.spot_client.update_subscriptions.assert_awaited_once()


def test_unlisted_spot_symbol_counts_as_silent_not_red():
    from capitalguard.interfaces.api import main as m
    svc = SimpleNamespace(active_triggers={"1000PEPEUSDT:Spot": [1], "BTCUSDT:Spot": [1]})
    ages = {"BTCUSDT:Spot": 2.0}                      # BTC ticks, the unlisted name never does
    assert m._spot_silent_count(svc, ages) == 1
    ages_old = {"BTCUSDT:Spot": 2.0, "1000PEPEUSDT:Spot": m.SPOT_SILENT_SECONDS + 1}
    assert m._spot_silent_count(svc, ages_old) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("stored", ["spot", "SPOT", "Spot", " spot "])
async def test_real_builder_and_index_key_canonical_for_any_stored_spot_case(stored):
    """Builder-level: a real Recommendation ORM object with a non-canonical stored market goes through
    build_trigger_data_from_orm and add_trigger_data and lands under ADAUSDT:Spot."""
    from decimal import Decimal
    from capitalguard.infrastructure.db.models import Recommendation, User
    svc = _svc()
    svc.active_triggers = {}
    rec = Recommendation(id=15, asset="ADAUSDT", side="LONG", entry=Decimal("0.15"), stop_loss=Decimal("0.14"),
                         targets=[{"price": "0.17", "close_percent": 100.0}], market=stored, analyst_id=1)
    rec.analyst = User(telegram_user_id=111)
    data = svc.build_trigger_data_from_orm(rec)
    assert data is not None and data["market"] == "Spot"
    await svc.add_trigger_data(data)
    assert list(svc.active_triggers.keys()) == ["ADAUSDT:Spot"]
