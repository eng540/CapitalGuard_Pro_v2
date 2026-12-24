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


def _engine(config=None):
    from capitalguard.application.strategy.engine import StrategyEngine
    return StrategyEngine(lifecycle_service=None, config=config)  # fails loudly if the signature changes


def _sl(eng, val):
    a = asyncio.run(eng.evaluate({"id": 1, "status": "ACTIVATED", "side": "LONG", "entry": "100", "stop_loss": "50",
        "profit_stop_active": True, "profit_stop_mode": "TRAILING", "profit_stop_trailing_value": val},
        {"high": "200", "low": "199", "close": "200", "ts": 1}))
    return a[0].new_sl


def test_boundary_matches_engine_actual_behaviour_default_and_production_config():
    from capitalguard.domain.protection_policy import TRAILING_PERCENT_MAX
    for eng in (_engine(), _engine({"percentage_threshold": TRAILING_PERCENT_MAX, "min_sl_move": "0"})):
        assert _sl(eng, "10") == D("180")      # 10% of 200
        assert _sl(eng, "12") == D("188")      # 12 as a price distance


def test_production_config_threshold_is_the_displayed_constant():
    """boot.py must pass the same threshold the prompt/notice describe; a literal there would let them drift."""
    import re, capitalguard.boot as boot
    from capitalguard.domain.protection_policy import TRAILING_PERCENT_MAX
    src = open(boot.__file__, encoding="utf-8").read()
    m = re.search(r'"percentage_threshold":\s*([^,}]+)', src)
    assert m and m.group(1).strip() == "TRAILING_PERCENT_MAX", "boot.py must use the shared constant, found: %r" % (m and m.group(1))
    assert TRAILING_PERCENT_MAX == D("10")


def test_a_different_configured_threshold_would_change_engine_but_not_the_text():
    # documents the coupling: text uses the constant, so any other config value must fail the test above
    assert _sl(_engine({"percentage_threshold": 5}), "10") == D("190")  # 10 > 5 -> price distance


def test_prompt_and_notice_text_in_handlers():
    from capitalguard.interfaces.telegram import management_handlers as mh
    src = open(mh.__file__, encoding="utf-8").read()
    assert "مسافة الوقف المتحرك" in src and "Trailing Step" not in src


def _life_for_notice(rec):
    from capitalguard.application.services.lifecycle_service import LifecycleService
    l = LifecycleService.__new__(LifecycleService)
    l.repo = MagicMock()
    l.repo.get_for_update.return_value = rec
    l.notify_reply = AsyncMock()
    l._commit_and_dispatch = AsyncMock()
    return l


def _rec():
    return SimpleNamespace(id=1, asset="BTCUSDT", market="Futures", side="LONG", entry=D("100"),
                           stop_loss=D("95"), targets=[{"price": "120", "close_percent": 100}],
                           order_type="LIMIT", exit_strategy="CLOSE_AT_FINAL_TP", leverage_x=None,
                           profit_stop_mode="NONE", profit_stop_active=False, profit_stop_price=None,
                           profit_stop_trailing_value=None, profit_stop_trailing_unit=None,
                           break_even_after_profit_pct=None, break_even_buffer=D("0"), is_shadow=False,
                           native_order_kind=None)


def test_set_trailing_notice_states_value_and_unit():
    rec = _rec()
    l = _life_for_notice(rec)
    asyncio.run(l.set_exit_strategy_async(1, "", "TRAILING", trailing_value=D("0.5"), active=True, session=MagicMock()))
    text = l.notify_reply.call_args.args[1]
    assert "0.5%" in text and "أسفل أعلى سعر وصل إليه" in text  # Arabic since 2026-12-18 (flood fix)
    assert l.notify_reply.call_args.kwargs["show_ref"] is False


def test_cancel_and_fixed_notices_are_plain_arabic():
    rec = _rec()
    l = _life_for_notice(rec)
    asyncio.run(l.set_exit_strategy_async(1, "", "FIXED", price=D("110"), active=True, session=MagicMock()))
    assert "عُدّل إعداد وقف الحماية · السجل محدّث" in l.notify_reply.call_args.args[1]
    asyncio.run(l.set_exit_strategy_async(1, "", "NONE", active=False, session=MagicMock()))
    assert "أُلغي إعداد وقف الحماية" in l.notify_reply.call_args.args[1]
