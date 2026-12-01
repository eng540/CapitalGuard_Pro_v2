import asyncio
from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import MagicMock, AsyncMock

import pytest

from capitalguard.domain.protection_policy import describe_trailing


@pytest.mark.parametrize("v,side,expect", [
    (D("0.5"), "LONG", "0.5% below the highest"),
    (D("10"), "SHORT", "10% above the lowest"),
    (D("12"), "LONG", "12 (price distance) below the highest"),
    (D("0.50000"), "long", "0.5% below the highest"),
])
def test_describe_trailing_matches_engine_unit_rule(v, side, expect):
    assert expect in describe_trailing(v, side)


@pytest.mark.parametrize("bad", [None, D("0"), D("-1"), D("NaN")])
def test_describe_trailing_unset(bad):
    assert describe_trailing(bad, "LONG") == "Trailing distance not set"


def test_boundary_matches_engine_actual_behaviour():
    from capitalguard.application.strategy.engine import StrategyEngine
    eng = StrategyEngine(lifecycle_service=None, config={"percentage_threshold": 10}) if "config" in StrategyEngine.__init__.__code__.co_varnames else None
    if eng is None:
        pytest.skip("engine config not injectable")
    def sl(val):
        a = asyncio.run(eng.evaluate({"id": 1, "status": "ACTIVATED", "side": "LONG", "entry": "100", "stop_loss": "50",
            "profit_stop_active": True, "profit_stop_mode": "TRAILING", "profit_stop_trailing_value": val},
            {"high": "200", "low": "199", "close": "200", "ts": 1}))
        return a[0].new_sl
    assert sl("10") == D("180")      # 10% of 200
    assert sl("12") == D("188")      # 12 as a price distance


def test_prompt_and_notice_text_in_handlers():
    from capitalguard.interfaces.telegram import management_handlers as mh
    src = open(mh.__file__, encoding="utf-8").read()
    assert "Trailing Distance" in src and "Trailing Step" not in src


def _life_for_notice(rec):
    from capitalguard.application.services.lifecycle_service import LifecycleService
    l = LifecycleService.__new__(LifecycleService)
    l.repo = MagicMock()
    l.repo.get_for_update.return_value = rec
    l.notify_reply = AsyncMock()
    l._commit_and_dispatch = AsyncMock()
    return l


def _rec():
    return SimpleNamespace(id=1, side="LONG", entry=D("100"), stop_loss=D("95"), profit_stop_mode="NONE",
                           profit_stop_active=False, profit_stop_price=None, profit_stop_trailing_value=None)


def test_set_trailing_notice_states_value_and_unit():
    rec = _rec()
    l = _life_for_notice(rec)
    asyncio.run(l.set_exit_strategy_async(1, "", "TRAILING", trailing_value=D("0.5"), active=True, session=MagicMock()))
    assert "0.5% below the highest price reached" in l.notify_reply.call_args.args[1]


def test_cancel_and_fixed_notices_unchanged():
    rec = _rec()
    l = _life_for_notice(rec)
    asyncio.run(l.set_exit_strategy_async(1, "", "FIXED", price=D("110"), active=True, session=MagicMock()))
    assert l.notify_reply.call_args.args[1] == "📈 Strategy: FIXED"
    asyncio.run(l.set_exit_strategy_async(1, "", "NONE", active=False, session=MagicMock()))
    assert l.notify_reply.call_args.args[1] == "❌ Strategy Cancelled"
