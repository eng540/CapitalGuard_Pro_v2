"""Prospective BE guard: refuse a breakeven stop unless a fresh price is on the safe side."""
import asyncio
from decimal import Decimal as D

import pytest

from capitalguard.application.services.lifecycle_service import LifecycleService


class _PS:
    def __init__(self, value=None, exc=None):
        self.value, self.exc, self.calls = value, exc, []

    async def get_cached_price(self, symbol, market, force_refresh=False):
        self.calls.append((symbol, market, force_refresh))
        if self.exc:
            raise self.exc
        return self.value


class _Alert:
    def __init__(self, ps):
        self.price_service = ps


def _life(ps):
    l = LifecycleService.__new__(LifecycleService)
    l.alert_service = _Alert(ps) if ps is not None else None
    return l


def _run(life, side, stop):
    return asyncio.run(life._refuse_breakeven_if_market_through(side, "SOLUSDT", "Futures", D(stop)))


@pytest.mark.parametrize("side,price", [("LONG", 101), ("SHORT", 99)])
def test_safe_side_allows_and_forces_refresh(side, price):
    ps = _PS(price)
    _run(_life(ps), side, "100")
    assert ps.calls == [("SOLUSDT", "Futures", True)]


@pytest.mark.parametrize("side,price", [("LONG", 100), ("LONG", 99), ("SHORT", 100), ("SHORT", 101)])
def test_price_at_or_beyond_stop_refuses(side, price):
    with pytest.raises(ValueError, match="beyond the breakeven"):
        _run(_life(_PS(price)), side, "100")


@pytest.mark.parametrize("ps", [_PS(None), _PS(0), _PS(-5), _PS(float("nan")), _PS(float("inf")), _PS(exc=RuntimeError("x")), _PS("abc")])
def test_missing_or_unusable_price_refuses_fail_closed(ps):
    with pytest.raises(ValueError, match="unavailable"):
        _run(_life(ps), "LONG", "100")


def test_no_price_service_wired_skips():
    _run(_life(None), "LONG", "100")


def test_recommendation_be_move_goes_through_the_guard_and_leaves_stop_unchanged():
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    from capitalguard.infrastructure.db.models import RecommendationStatusEnum as R

    rec = SimpleNamespace(id=1, status=R.ACTIVE, entry=D("100"), side="LONG", asset="SOLUSDT", market="Futures",
                          stop_loss=D("95"), targets=[{"price": "110", "close_percent": 100}])
    life = _life(_PS(99.0))
    life.repo = MagicMock()
    life.repo.get_for_update.return_value = rec
    with pytest.raises(ValueError, match="beyond the breakeven"):
        asyncio.run(life.move_sl_to_breakeven_async(1, MagicMock()))
    assert rec.stop_loss == D("95")
