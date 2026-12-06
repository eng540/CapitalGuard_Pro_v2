"""F-52: bare BTC/ETH expand to a USDT pair; every other input keeps its prior result."""
import asyncio

import pytest

from capitalguard.application.services.price_service import PriceService


@pytest.mark.parametrize("raw,expected", [
    ("BTC", "BTCUSDT"), ("eth", "ETHUSDT"), (" btc ", "BTCUSDT"),
    # unchanged behavior
    ("BTCUSDT", "BTCUSDT"), ("ETHBTC", "ETHBTC"), ("SOL", "SOLUSDT"), ("DOGE", "DOGEUSDT"),
    ("WBTC", "WBTC"), ("usdc", "USDC"), ("BTCUSDTPERP", "BTCUSDTPERP"), ("", ""), (None, ""),
    ("TOOLONGSYM", "TOOLONGSYM"),
    # F-52: a quote token only counts as a pair when it is the suffix; short symbols
    # that merely contain one (leveraged tokens) expand to the USDT pair.
    ("BTCUP", "BTCUPUSDT"), ("ETHUP", "ETHUPUSDT"),
    # the established 2-5 char expansion guard still applies to longer symbols
    ("ETHDOWN", "ETHDOWN"),
    # real pairs keep passing through untouched
    ("SOLUSDT", "SOLUSDT"), ("BTCPERP", "BTCPERP"), ("ETHBUSD", "ETHBUSD"),
])
def test_normalize_symbol(raw, expected):
    assert PriceService()._normalize_symbol(raw) == expected


def test_get_price_for_bare_btc_queries_the_pair(monkeypatch):
    """Through-site: the pair, not the bare asset, reaches the price lookup key."""
    svc = PriceService()
    seen = []
    orig = svc._l0_key
    monkeypatch.setattr(svc, "_l0_key", lambda sym, market: seen.append(sym) or orig(sym, market))
    for name in ("get_cached_price", "get_price", "get_preview_price"):
        fn = getattr(svc, name, None)
        if fn is None:
            continue
        try:
            r = fn("BTC", "Spot")
            if asyncio.iscoroutine(r):
                asyncio.run(asyncio.wait_for(r, 0.5))
        except Exception:  # noqa: BLE001 - network/cache absent; only the key matters
            pass
        if seen:
            break
    assert seen and set(seen) == {"BTCUSDT"}
