"""M2 (Smart Forwarding): one instrument is one key (SYMBOL:Market) however many items watch it, and however its market is
spelled; the same item is never listed twice; Spot and Futures of one symbol are two different instruments."""
import asyncio
import threading
from unittest.mock import MagicMock

import pytest

from capitalguard.application.services.alert_service import AlertService


def _svc():
    s = AlertService.__new__(AlertService)
    s.active_triggers = {}
    s._triggers_lock = None
    s._sync_lock = threading.RLock()
    s._diag_lock = threading.RLock()
    s._trigger_loaded = {}
    s._index_generation = 0
    s.strategy_engine = MagicMock()
    return s


def _add(s, item_type, item_id, market, asset="BTCUSDT"):
    d = {"id": item_id, "item_type": item_type, "asset": asset}
    if market != "<absent>":
        d["market"] = market
    asyncio.run(s.add_trigger_data(d))


def test_every_spelling_of_futures_and_every_item_kind_share_one_key():
    s = _svc()
    _add(s, "recommendation", 1, "Futures")
    _add(s, "user_trade", 2, "FUTURES")
    _add(s, "user_trade", 3, "future")
    _add(s, "user_trade", 5, "<absent>")
    _add(s, "user_trade", 6, "Futures", asset="btcusdt")
    assert list(s.active_triggers) == ["BTCUSDT:Futures"]
    assert sorted(t["id"] for t in s.active_triggers["BTCUSDT:Futures"]) == [1, 2, 3, 5, 6]


def test_spot_is_a_different_instrument_from_futures():
    s = _svc()
    _add(s, "user_trade", 1, "Futures")
    _add(s, "user_trade", 2, "spot")
    _add(s, "user_trade", 3, "SPOT")
    assert sorted(s.active_triggers) == ["BTCUSDT:Futures", "BTCUSDT:Spot"]
    assert [t["id"] for t in s.active_triggers["BTCUSDT:Spot"]] == [2, 3]


def test_the_same_item_is_never_tracked_twice():
    s = _svc()
    for _ in range(3):
        _add(s, "user_trade", 9, "Futures")
    _add(s, "user_trade", 9, "FUTURES")  # same item, another spelling: still one entry
    assert len(s.active_triggers["BTCUSDT:Futures"]) == 1


def test_a_recommendation_and_a_user_trade_with_the_same_id_are_two_items():
    s = _svc()
    _add(s, "recommendation", 5, "Futures")
    _add(s, "user_trade", 5, "Futures")
    assert len(s.active_triggers["BTCUSDT:Futures"]) == 2


@pytest.mark.parametrize("market", ["Margin", "perp-dex"])
def test_an_unknown_market_is_its_own_unmatched_key_never_merged_into_futures(market):
    s = _svc()
    _add(s, "user_trade", 1, "Futures")
    _add(s, "user_trade", 2, market)
    assert "BTCUSDT:Futures" in s.active_triggers and len(s.active_triggers["BTCUSDT:Futures"]) == 1
    assert f"BTCUSDT:{market}" in s.active_triggers
