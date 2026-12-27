"""CPU-burn reduction batch 2026-12-27: behaviour-equivalence proofs.

Each test pins the observable result of an optimisation to the previous
implementation's result: Decimal fast paths, deferred ScalarCrossing
rendering, raw card-quote storage, strategy prefilter/hook payload,
role-menu no-op reconcile, owner-ops empty-scan skips, price-cache L1
direct write, and the pending-notice-intent migration shape.
"""
import asyncio
import time
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from capitalguard.application.services.activation_contract import (
    _d, _side, entry_touched, level_touched,
)
from capitalguard.domain.scalar_crossing import ScalarCrossing
from capitalguard.infrastructure.market.card_quotes import StreamCardQuotes


# --- activation contract fast paths -------------------------------------

@pytest.mark.parametrize("value", [
    Decimal("100.5"), Decimal("0"), Decimal("-3"), Decimal("NaN"),
    Decimal("Infinity"), "100.5", "1,000.25", 100.5, 0, -1, None, True,
    "abc", "", float("nan"),
])
def test_d_fast_path_matches_string_round_trip(value):
    def legacy(v):
        if v is None or isinstance(v, bool):
            return None
        try:
            out = Decimal(str(v).replace(",", ""))
        except Exception:
            return None
        return out if out.is_finite() and out > 0 else None
    assert _d(value) == legacy(value)


@pytest.mark.parametrize("side", ["LONG", "SHORT", "long", " short ", None, "", "BUY"])
def test_side_fast_path(side):
    expected = str(side or "").strip().upper()
    assert _side(side) == (expected if expected in {"LONG", "SHORT"} else None)


def test_level_and_entry_touched_with_decimal_inputs():
    assert level_touched("LONG", Decimal("110"), low=Decimal("100"),
                         high=Decimal("110"), kind="TP") is True
    assert level_touched("LONG", Decimal("90"), low=Decimal("100"),
                         high=Decimal("110"), kind="SL") is False
    assert entry_touched("SHORT", "LIMIT", Decimal("105"), low=Decimal("100"),
                         high=Decimal("106"), reference_price=Decimal("100")) is True


# --- ScalarCrossing deferred rendering -----------------------------------

def _payload(**over):
    base = {"scalar_source_market": "Futures", "venue_ts": 1766880000123,
            "agg_id": 42, "replay": False}
    base.update(over)
    return base


def test_scalar_crossing_record_identical():
    crossing = ScalarCrossing.from_stream_point(
        _payload(), "Futures", "btcusdt", Decimal("100"), Decimal("100"), Decimal("100"))
    assert crossing.record() == {
        "status": "OBSERVED", "venue": "BINANCE", "market": "Futures",
        "symbol": "BTCUSDT", "observed_at_utc": "2025-12-28T00:00:00.123000+00:00",
        "agg_trade_id": "42", "source": "LIVE_AGGTRADE",
    }
    assert crossing.observed_at_utc == "2025-12-28T00:00:00.123000+00:00"


def test_scalar_crossing_missing_forms_unchanged():
    assert ScalarCrossing.from_stream_point(
        _payload(venue_ts=253402300800000), "Futures", "BTCUSDT",
        Decimal(1), Decimal(1), Decimal(1)).record() == {
        "status": "UNAVAILABLE", "reason": "MISSING_POINT_EVIDENCE"}
    assert ScalarCrossing.from_stream_point(
        _payload(window=True), "Futures", "BTCUSDT",
        Decimal(1), Decimal(1), Decimal(1)).missing_reason == "COLLAPSED_WINDOW"
    assert ScalarCrossing().observed_at_utc is None


# --- card quotes raw storage ---------------------------------------------

def _quote_packet(price=100.5, age_s=0.0, **over):
    packet = {"symbol": "BTCUSDT", "price": price, "replay": False,
              "venue_ts": int((time.time() - age_s) * 1000)}
    packet.update(over)
    return packet


def test_card_quotes_get_latest_values():
    quotes = StreamCardQuotes()
    quotes.observe("Futures", _quote_packet(100.5))
    got = quotes.get("BTCUSDT", "Futures")
    assert got is not None and got.price == Decimal("100.5")
    assert got.source == "BINANCE_WS" and got.symbol == "BTCUSDT"
    latest = quotes.latest()
    assert latest is not None and latest.price == Decimal("100.5")


def test_card_quotes_rejects_stale_invalid_and_older():
    quotes = StreamCardQuotes()
    quotes.observe("Futures", _quote_packet(100.5, age_s=60))     # stale
    quotes.observe("Futures", _quote_packet(-1))                  # invalid price
    quotes.observe("Futures", _quote_packet("abc"))               # invalid price
    quotes.observe("Futures", _quote_packet(100.5, replay=True))  # replay
    assert quotes.get("BTCUSDT", "Futures") is None
    quotes.observe("Futures", _quote_packet(101.0))
    older = _quote_packet(99.0, age_s=5)
    quotes.observe("Futures", older)                              # older stamp
    assert quotes.get("BTCUSDT", "Futures").price == Decimal("101.0")
    quotes.observe("Futures", {"symbol": "BTCUSDT", "control": "unsubscribed"})
    assert quotes.get("BTCUSDT", "Futures") is None


# --- strategy engine hook payload + prefilter equivalence ----------------

def test_engine_state_hook_payload_only_when_registered():
    from capitalguard.application.strategy.engine import StrategyEngine
    engine = StrategyEngine(lifecycle_service=None)
    rec = {"id": 7, "status": "ACTIVE", "side": "LONG", "entry": Decimal("100"),
           "stop_loss": Decimal("90"), "profit_stop_active": True,
           "profit_stop_mode": "FIXED", "profit_stop_price": Decimal("110")}
    tick = {"high": Decimal("105"), "low": Decimal("105"),
            "close": Decimal("105"), "ts": 1}
    assert asyncio.run(engine.evaluate_batch([rec], tick)) == []
    seen = []
    engine.register_hook("on_state_changed", lambda rec_id, state: seen.append((rec_id, state)))
    assert asyncio.run(engine.evaluate_batch([rec], tick)) == []
    assert seen and seen[-1][0] == 7 and isinstance(seen[-1][1], dict)


def test_strategy_prefilter_matches_engine_eligibility():
    from capitalguard.application.services.alert_service import AlertService
    svc = AlertService.__new__(AlertService)
    svc.strategy_engine = SimpleNamespace(evaluate_batch=AsyncMock(return_value=[]))
    triggers = [
        {"item_type": "recommendation", "native_order_kind": None,
         "status": "PENDING", "profit_stop_active": True},
        {"item_type": "recommendation", "native_order_kind": None,
         "status": "ACTIVE", "profit_stop_active": False},
        {"item_type": "recommendation", "native_order_kind": None,
         "status": "ACTIVE", "profit_stop_active": True},
        {"item_type": "user_trade", "native_order_kind": None,
         "status": "ACTIVE", "profit_stop_active": True},
    ]
    asyncio.run(svc._evaluate_strategy_actions("BTCUSDT:Futures", triggers, {}))
    passed = svc.strategy_engine.evaluate_batch.await_args.args[0]
    assert passed == [triggers[2]]


# --- role menu reconcile is a no-op that never touches the journal -------

def test_role_menu_reconcile_noop(monkeypatch):
    from capitalguard.interfaces.telegram import role_menu as role
    monkeypatch.setattr(role, "_stored_scopes",
                        Mock(side_effect=AssertionError("journal must not be queried")))
    bot = SimpleNamespace(delete_my_commands=AsyncMock())
    assert asyncio.run(role.reconcile_removed_test_scopes(bot)) is None
    bot.delete_my_commands.assert_not_awaited()


# --- owner ops empty scans ------------------------------------------------

def test_enqueue_incidents_empty_skips_alarm_scan():
    from capitalguard.application.services import owner_operations as ops
    session = SimpleNamespace(query=Mock(side_effect=AssertionError("no query expected")))
    assert ops.enqueue_incidents(session, [], admin_id=123) == {}


# --- price cache L1 direct write ------------------------------------------

def test_price_cache_l1_direct_write_matches_set():
    from capitalguard.infrastructure.price_cache import AdvancedCacheSystem
    cache = AdvancedCacheSystem(redis_url=None)
    assert cache.l2_configured() is False
    cache.set_l1("price:FUTURES:BTCUSDT", 100.5, ttl=10)
    assert asyncio.run(cache.get("price:FUTURES:BTCUSDT")) == 100.5


# --- migration shape -------------------------------------------------------

def test_notice_intent_index_migration_is_postgres_guarded():
    import importlib.util
    from pathlib import Path
    path = (Path(__file__).resolve().parents[1]
            / "alembic/versions/20261227_cpu_pending_notice_intent_indexes.py")
    spec = importlib.util.spec_from_file_location("cpu_idx_migration", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.down_revision == "20261223e_outputs_e_read_at"
    source = path.read_text()
    assert "postgresql" in source and "private_notice_intent" in source
