import asyncio
from decimal import Decimal

import pytest

from capitalguard.application.strategy.engine import MoveSLAction, StrategyEngine
from capitalguard.domain.protection_policy import ProtectionPolicy, ProtectionPolicyError


def test_long_trailing_policy_is_valid():
    policy = ProtectionPolicy.from_record({
        "profit_stop_mode": "TRAILING",
        "profit_stop_active": True,
        "side": "LONG",
        "entry": "100",
        "stop_loss": "95",
        "profit_stop_trailing_value": "5",
    })
    policy.validate()
    assert policy.side == "LONG"


def test_short_break_even_policy_is_valid():
    policy = ProtectionPolicy.from_record({
        "profit_stop_mode": "BREAK_EVEN",
        "profit_stop_active": True,
        "side": "SHORT",
        "entry": "100",
        "stop_loss": "105",
        "break_even_after_profit_pct": "2",
        "break_even_buffer": "0.5",
    })
    policy.validate()
    assert policy.break_even_buffer == Decimal("0.5")


@pytest.mark.parametrize(
    "record, message",
    [
        ({"profit_stop_mode": "TRAILING", "profit_stop_active": True, "side": "LONG", "entry": 100, "stop_loss": 0, "profit_stop_trailing_value": 5}, "stop_loss must be positive"),
        ({"profit_stop_mode": "BREAK_EVEN", "profit_stop_active": True, "side": "SHORT", "entry": 0, "stop_loss": 99, "break_even_after_profit_pct": 2}, "entry must be positive"),
        ({"profit_stop_mode": "TRAILING", "profit_stop_active": True, "side": "LONG", "entry": 100, "stop_loss": 95, "profit_stop_trailing_value": 0}, "positive trailing"),
        ({"profit_stop_mode": "BREAK_EVEN", "profit_stop_active": True, "side": "LONG", "entry": 100, "stop_loss": 95, "break_even_after_profit_pct": 0}, "positive profit threshold"),
    ],
)
def test_invalid_protection_policy_is_rejected(record, message):
    with pytest.raises(ProtectionPolicyError, match=message):
        ProtectionPolicy.from_record(record).validate()


def test_engine_skips_invalid_policy_without_emitting_action():
    engine = StrategyEngine(lifecycle_service=None)
    actions = asyncio.run(engine.evaluate({
        "id": 903,
        "status": "ACTIVATED",
        "side": "LONG",
        "entry": "100",
        "stop_loss": "0",
        "profit_stop_active": True,
        "profit_stop_mode": "TRAILING",
        "profit_stop_trailing_value": "5",
    }, {"high": "120", "low": "118", "close": "119", "ts": 1}))
    assert actions == []


def test_engine_uses_policy_for_short_trailing():
    engine = StrategyEngine(lifecycle_service=None)
    actions = asyncio.run(engine.evaluate({
        "id": 904,
        "status": "ACTIVATED",
        "side": "SHORT",
        "entry": "100",
        "stop_loss": "105",
        "profit_stop_active": True,
        "profit_stop_mode": "TRAILING",
        "profit_stop_trailing_value": "5",
    }, {"high": "82", "low": "80", "close": "81", "ts": 1}))
    assert len(actions) == 1
    assert isinstance(actions[0], MoveSLAction)
    assert actions[0].new_sl == Decimal("84.0")


@pytest.mark.parametrize("side,entry,stop,mode,extra", [
    ("LONG", 100, 100, "FIXED", {"profit_stop_price": 110}),
    ("LONG", 100, 103, "TRAILING", {"profit_stop_trailing_value": "0.5"}),
    ("SHORT", 100, 97, "FIXED", {"profit_stop_price": 90}),
    ("SHORT", 100, 100, "TRAILING", {"profit_stop_trailing_value": 1}),
])
def test_stop_already_moved_to_breakeven_or_profit_still_accepts_profit_protection(side, entry, stop, mode, extra):
    rec = {"profit_stop_mode": mode, "profit_stop_active": True, "side": side, "entry": entry, "stop_loss": stop, **extra}
    ProtectionPolicy.from_record(rec).validate()


def test_engine_keeps_trailing_after_stop_ratcheted_into_profit():
    engine = StrategyEngine(lifecycle_service=None)
    actions = asyncio.run(engine.evaluate({
        "id": 904, "status": "ACTIVATED", "side": "LONG", "entry": "100", "stop_loss": "101",
        "profit_stop_active": True, "profit_stop_mode": "TRAILING", "profit_stop_trailing_value": "5",
    }, {"high": "130", "low": "128", "close": "129", "ts": 1}))
    assert actions, "trailing must keep working once the stop is above entry"


def test_engine_keeps_short_trailing_after_stop_ratcheted_into_profit():
    engine = StrategyEngine(lifecycle_service=None)
    actions = asyncio.run(engine.evaluate({
        "id": 905, "status": "ACTIVATED", "side": "SHORT", "entry": "100", "stop_loss": "99",
        "profit_stop_active": True, "profit_stop_mode": "TRAILING", "profit_stop_trailing_value": "5",
    }, {"high": "72", "low": "70", "close": "71", "ts": 1}))
    assert actions and isinstance(actions[0], MoveSLAction)
    assert actions[0].new_sl < Decimal("99")


# Direction rules removed from profit-protection validation still live at their own layers.
@pytest.mark.parametrize("side,sl,msg", [
    ("LONG", 100, "LONG SL must be < Entry"),
    ("LONG", 103, "LONG SL must be < Entry"),
    ("SHORT", 100, "SHORT SL must be > Entry"),
    ("SHORT", 97, "SHORT SL must be > Entry"),
])
def test_manual_and_creation_sl_direction_rule_still_enforced(side, sl, msg):
    from capitalguard.application.services.lifecycle_service import _validate_recommendation_data
    tp = [{"price": Decimal("110") if side == "LONG" else Decimal("90"), "close_percent": 100}]
    with pytest.raises(ValueError, match=msg):
        _validate_recommendation_data(side, Decimal("100"), Decimal(sl), tp, is_breakeven_move=False)


def test_breakeven_move_path_still_allows_stop_at_entry_but_not_far_beyond():
    from capitalguard.application.services.lifecycle_service import _validate_recommendation_data
    tp = [{"price": Decimal("110"), "close_percent": 100}]
    _validate_recommendation_data("LONG", Decimal("100"), Decimal("100"), tp, is_breakeven_move=True)
    with pytest.raises(ValueError, match="breakeven SL cannot be more than"):
        _validate_recommendation_data("LONG", Decimal("100"), Decimal("103"), tp, is_breakeven_move=True)
