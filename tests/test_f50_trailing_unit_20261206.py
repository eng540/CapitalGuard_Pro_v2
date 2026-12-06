# tests/test_f50_trailing_unit_20261206.py
"""F-50: a stored trailing unit wins over the <=10 heuristic; without one, the heuristic is byte-identical.

Acceptance shape: trailing 5 as a percentage and trailing 5 as a price
distance give different stops. LONG, reference high 120: 5% -> SL 114,
absolute 5 -> SL 115. Removing the engine's unit read fails the first two
tests; legacy rows (None/'legacy_guess') keep the old interpretation.
"""
import asyncio
from decimal import Decimal

from capitalguard.application.strategy.engine import MoveSLAction, StrategyEngine
from capitalguard.domain.protection_policy import describe_trailing

D = Decimal


def _trigger(unit):
    return {
        "id": 950,
        "status": "ACTIVATED",
        "side": "LONG",
        "entry": D("100"),
        "stop_loss": D("95"),
        "profit_stop_active": True,
        "profit_stop_mode": "TRAILING",
        "profit_stop_trailing_value": D("5"),
        "profit_stop_trailing_unit": unit,
    }


def _new_sl(unit):
    engine = StrategyEngine(lifecycle_service=None)
    actions = asyncio.run(engine.evaluate(_trigger(unit), {"high": "120", "low": "118", "close": "119", "ts": 1}))
    assert len(actions) == 1 and isinstance(actions[0], MoveSLAction)
    return D(str(actions[0].new_sl))


def test_stored_percentage_unit_interprets_5_as_percent():
    assert _new_sl("percentage") == D("114")  # 120 - 5% of 120


def test_stored_price_distance_unit_interprets_5_as_absolute():
    assert _new_sl("price_distance") == D("115")  # 120 - 5


def test_missing_or_legacy_unit_keeps_heuristic():
    assert _new_sl(None) == D("114")  # 5 <= 10 heuristic: percent
    assert _new_sl("legacy_guess") == D("114")


def test_describe_trailing_honors_unit():
    assert "%" in describe_trailing(D("5"), "LONG", unit="percentage")
    assert "price distance" in describe_trailing(D("5"), "LONG", unit="price_distance")
    assert "%" in describe_trailing(D("5"), "LONG", unit="legacy_guess")
    assert "%" in describe_trailing(D("5"), "LONG")
