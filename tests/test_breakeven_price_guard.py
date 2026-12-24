"""Prospective BE guard: Binance-only live price, fetched before the row lock, time-bounded, fail closed."""
import asyncio
from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.application.services import price_service as ps_mod
from capitalguard.application.services.price_service import PriceService

UNAVAILABLE = "Cannot move to BE: live price unavailable, try again."
BEYOND = "Cannot move to BE: price is already beyond the breakeven level."


class _PS:
    def __init__(self, value=None, exc=None, delay=0):
        self.value, self.exc, self.delay, self.calls = value, exc, delay, []

    async def get_binance_live_price(self, symbol, market="Futures"):
        self.calls.append((symbol, market))
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.exc:
            raise self.exc
        return self.value

    async def get_cached_price(self, *a, **k):  # the generic path must never be used by the guard
        raise AssertionError("guard must not use the generic cached/fallback price")


def _life(ps):
    l = LifecycleService.__new__(LifecycleService)
    l.alert_service = SimpleNamespace(price_service=ps) if ps is not None else None
    return l


def _fetch(life, asset="SOLUSDT", market="Futures"):
    return asyncio.run(life._fetch_breakeven_price(asset, market))


# ---- fetch: source, bounds, fail closed ----
def test_fetch_uses_binance_only_method_with_market():
    ps = _PS(101)
    assert _fetch(_life(ps), market="Spot") == D("101")
    assert ps.calls == [("SOLUSDT", "Spot")]


@pytest.mark.parametrize("ps", [_PS(None), _PS(0), _PS(-5), _PS(float("nan")), _PS(float("inf")), _PS("abc"), _PS(exc=RuntimeError("x"))])
def test_fetch_unusable_price_is_none(ps):
    assert _fetch(_life(ps)) is None


def test_fetch_timeout_is_bounded_and_none():
    life = _life(_PS(101, delay=5))
    life._BE_PRICE_TIMEOUT_SECONDS = 0.05
    t = asyncio.get_event_loop_policy().new_event_loop()
    try:
        assert t.run_until_complete(life._fetch_breakeven_price("SOLUSDT", "Futures")) is None
    finally:
        t.close()


def test_fetch_without_wiring_or_without_binance_method_is_none():
    assert _fetch(_life(None)) is None
    assert _fetch(_life(SimpleNamespace())) is None  # a service lacking get_binance_live_price: never falls back


def test_fetch_none_asset_is_none():
    assert _fetch(_life(_PS(101)), asset=None) is None


# ---- pure check ----
@pytest.mark.parametrize("side,price", [("LONG", 101), ("SHORT", 99)])
def test_safe_side_allows(side, price):
    _life(None)._refuse_breakeven_if_market_through(side, D(price), D("100"))


@pytest.mark.parametrize("side,price", [("LONG", 100), ("LONG", 99), ("SHORT", 100), ("SHORT", 101)])
def test_at_or_beyond_refuses(side, price):
    with pytest.raises(ValueError) as e:
        _life(None)._refuse_breakeven_if_market_through(side, D(price), D("100"))
    assert str(e.value) == BEYOND


@pytest.mark.parametrize("bad", [D("NaN"), D("Infinity"), D("-Infinity"), D("0"), D("-1")])
def test_pure_check_refuses_nonfinite_or_nonpositive_price_as_unavailable(bad):
    for side in ("LONG", "SHORT"):
        with pytest.raises(ValueError) as e:
            _life(None)._refuse_breakeven_if_market_through(side, bad, D("100"))
        assert str(e.value) == UNAVAILABLE


def test_snapshot_helper_returns_asset_and_binance_price():
    life = _life(_PS(101))
    assert asyncio.run(life.snapshot_breakeven_price_async("SOLUSDT")) == (("SOLUSDT", "Futures"), D("101"))
    assert asyncio.run(_life(None).snapshot_breakeven_price_async("SOLUSDT")) == (("SOLUSDT", "Futures"), None)


def test_missing_price_refuses():
    with pytest.raises(ValueError) as e:
        _life(None)._refuse_breakeven_if_market_through("LONG", None, D("100"))
    assert str(e.value) == UNAVAILABLE


# ---- rec path through the real method: refuses before the stop changes, price fetched before the lock ----
def _rec_life(price_service, rec):
    life = _life(price_service)
    order = []
    life.repo = MagicMock()
    life.repo.get_for_update.side_effect = lambda s, i: (order.append("lock"), rec)[1]
    sess = MagicMock()
    sess.query.return_value.filter.return_value.first.return_value = ("SOLUSDT", "Futures")
    return life, sess, order


def _rec():
    from capitalguard.infrastructure.db.models import RecommendationStatusEnum as R
    return SimpleNamespace(id=1, status=R.ACTIVE, entry=D("100"), side="LONG", asset="SOLUSDT", market="Futures",
                           stop_loss=D("95"), targets=[{"price": "110", "close_percent": 100}])


@pytest.mark.parametrize("ps,msg", [(_PS(99.0), BEYOND), (_PS(None), UNAVAILABLE), (_PS(exc=RuntimeError("x")), UNAVAILABLE)])
def test_recommendation_be_refused_stop_unchanged(ps, msg):
    rec = _rec()
    life, sess, order = _rec_life(ps, rec)
    with pytest.raises(ValueError) as e:
        asyncio.run(life.move_sl_to_breakeven_async(1, sess))
    assert str(e.value) == msg and rec.stop_loss == D("95")


def test_recommendation_price_is_fetched_before_the_lock():
    rec = _rec()
    ps = _PS(99.0)
    life, sess, order = _rec_life(ps, rec)
    orig = ps.get_binance_live_price

    async def spy(symbol, market="Futures"):
        order.append("fetch")
        return await orig(symbol, market)
    ps.get_binance_live_price = spy
    with pytest.raises(ValueError):
        asyncio.run(life.move_sl_to_breakeven_async(1, sess))
    assert order == ["fetch", "lock"]


def test_recommendation_row_changed_between_fetch_and_lock_refuses():
    rec = _rec()
    rec.asset = "ETHUSDT"
    life, sess, order = _rec_life(_PS(150.0), rec)
    with pytest.raises(ValueError) as e:
        asyncio.run(life.move_sl_to_breakeven_async(1, sess))
    assert str(e.value) == UNAVAILABLE and rec.stop_loss == D("95")


# ---- PriceService.get_binance_live_price: Binance only, no fallback, no cache ----
def _real_ps():
    return PriceService.__new__(PriceService)


def test_binance_live_price_never_touches_coingecko_or_cache(monkeypatch):
    calls = []

    async def fake(symbol, spot, **kw):
        calls.append((symbol, spot))
        return None

    class _Boom:
        def __init__(self, *a, **k):
            raise AssertionError("CoinGecko must not be used")
    monkeypatch.setattr(ps_mod.BinancePricing, "get_price", staticmethod(fake))
    monkeypatch.setattr(ps_mod, "CoinGeckoClient", _Boom)
    assert asyncio.run(_real_ps().get_binance_live_price("SOLUSDT", "Futures")) is None
    assert calls == [("SOLUSDT", False)]


def test_binance_live_price_spot_flag_and_value(monkeypatch):
    async def fake(symbol, spot, **kw):
        return 12.5 if spot else 13.5
    monkeypatch.setattr(ps_mod.BinancePricing, "get_price", staticmethod(fake))
    assert asyncio.run(_real_ps().get_binance_live_price("SOLUSDT", "Spot")) == 12.5
    assert asyncio.run(_real_ps().get_binance_live_price("SOLUSDT", "Futures")) == 13.5


def test_binance_live_price_exception_is_none(monkeypatch):
    async def fake(symbol, spot, **kw):
        raise RuntimeError("x")
    monkeypatch.setattr(ps_mod.BinancePricing, "get_price", staticmethod(fake))
    assert asyncio.run(_real_ps().get_binance_live_price("SOLUSDT")) is None


# ---- Telegram static text ----
def test_telegram_shows_the_two_guard_refusals_as_distinct_static_text():
    from capitalguard.interfaces.telegram.management_handlers import _user_error_text
    assert "تجاوز مستوى التعادل" in _user_error_text(ValueError(BEYOND))
    assert "السعر الحي غير متاح" in _user_error_text(ValueError(UNAVAILABLE))
    assert "لم يتغيّر شيء" in _user_error_text(ValueError(BEYOND))
    assert _user_error_text(ValueError("Cannot move to BE: something upstream 123")) not in (
        _user_error_text(ValueError(BEYOND)), _user_error_text(ValueError(UNAVAILABLE)))


# ---- web: static 409 mapping via WebCommandError ----
def test_web_command_maps_only_the_guard_refusals_to_webcommanderror():
    from capitalguard.application.services import web_command_service as w
    assert w._BE_GUARD_REFUSALS == frozenset({UNAVAILABLE, BEYOND})
