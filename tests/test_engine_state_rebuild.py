"""A trigger-index rebuild must keep trailing high-water state (real AlertService._apply_new_index)."""
import asyncio
from decimal import Decimal

from capitalguard.application.services.alert_service import AlertService
from capitalguard.application.strategy.engine import StrategyEngine
from capitalguard.domain.entities import RecommendationStatus, UserTradeStatus

KEY = "BTCUSDT:Futures"


def _rec(i=5, **kw):
    d = {"id": i, "item_type": "recommendation", "status": RecommendationStatus.ACTIVE, "side": "LONG",
         "entry": Decimal("100"), "stop_loss": Decimal("95"), "targets": [], "asset": "BTCUSDT", "market": "Futures",
         "profit_stop_active": True, "profit_stop_mode": "TRAILING", "profit_stop_trailing_value": Decimal("5")}
    d.update(kw)
    return d


def _svc():
    return AlertService(None, None, None, StrategyEngine(lifecycle_service=None))


def test_rebuild_keeps_trailing_high_water_mark():
    svc = _svc()
    svc._apply_new_index({KEY: [_rec()]})
    asyncio.run(svc.strategy_engine.evaluate(_rec(), {"high": "130", "low": "128", "close": "129", "ts": 1}))
    assert svc.strategy_engine._state[5].highest == Decimal("130")
    svc._apply_new_index({KEY: [_rec()]})  # an edit-triggered or periodic rebuild
    assert svc.strategy_engine._state[5].highest == Decimal("130")
    # Trailing value 5 is a percent: the kept mark 130 gives 123.50. A reset mark (tick high 126) would
    # give 119.70. (The rec dict here carries the stale stop 95; with the real stored stop 123.50 the engine's
    # own better-than-current guard would suppress 119.70, see the monotonic test below.)
    actions = asyncio.run(svc.strategy_engine.evaluate(_rec(), {"high": "126", "low": "125", "close": "125", "ts": 2}))
    assert [a.new_sl for a in actions] == [Decimal("123.50")], [getattr(a, "new_sl", a) for a in actions]


def test_rebuild_prunes_removed_and_initializes_new_recommendations():
    svc = _svc()
    svc._apply_new_index({KEY: [_rec(5), _rec(6)]})
    svc._apply_new_index({KEY: [_rec(6), _rec(7)]})
    assert sorted(svc.strategy_engine._state) == [6, 7]


def test_rebuild_gives_no_engine_state_to_user_trades():
    svc = _svc()
    trade = _rec(5, item_type="user_trade", status=UserTradeStatus.ACTIVATED)
    svc._apply_new_index({KEY: [trade]})
    assert svc.strategy_engine._state == {}


def test_same_id_entry_change_reseeds_instead_of_carrying_old_high():
    """Reviewer probe: pending rec entry 100 edited to 90, rebuild, then ACTIVE tick 91/90."""
    svc = _svc()
    pend = _rec(5, status=RecommendationStatus.PENDING)
    svc._apply_new_index({KEY: [pend]})
    assert svc.strategy_engine._state[5].highest == Decimal("100")
    edited = _rec(5, status=RecommendationStatus.PENDING, entry=Decimal("90"), stop_loss=Decimal("85"))
    svc._apply_new_index({KEY: [edited]})
    active = _rec(5, entry=Decimal("90"), stop_loss=Decimal("85"))
    svc._apply_new_index({KEY: [active]})
    assert svc.strategy_engine._state[5].highest == Decimal("90")
    actions = asyncio.run(svc.strategy_engine.evaluate(active, {"high": "91", "low": "90", "close": "90", "ts": 1}))
    assert [a.new_sl for a in actions] == [Decimal("86.45")], [getattr(a, "new_sl", a) for a in actions]


def test_same_id_changed_side_asset_or_trailing_value_reseeds_only_that_id():
    svc = _svc()
    svc._apply_new_index({KEY: [_rec(5), _rec(6)]})
    asyncio.run(svc.strategy_engine.evaluate(_rec(5), {"high": "130", "low": "128", "close": "129", "ts": 1}))
    asyncio.run(svc.strategy_engine.evaluate(_rec(6), {"high": "140", "low": "138", "close": "139", "ts": 1}))
    svc._apply_new_index({KEY: [_rec(5, profit_stop_trailing_value=Decimal("3")), _rec(6)]})
    assert svc.strategy_engine._state[5].highest == Decimal("100")  # trailing value changed: re-seeded
    assert svc.strategy_engine._state[6].highest == Decimal("140")  # unchanged: kept


def test_numerically_equal_decimal_representations_keep_the_mark():
    svc = _svc()
    svc._apply_new_index({KEY: [_rec(5)]})
    asyncio.run(svc.strategy_engine.evaluate(_rec(5), {"high": "130", "low": "128", "close": "129", "ts": 1}))
    same = _rec(5, entry=Decimal("100.00000000"), profit_stop_trailing_value=Decimal("5.000"))
    svc._apply_new_index({KEY: [same]})
    assert svc.strategy_engine._state[5].highest == Decimal("130")
    svc._apply_new_index({KEY: [_rec(5, entry=Decimal("100.5"))]})
    assert svc.strategy_engine._state[5].highest == Decimal("100.5")


def test_engine_never_emits_a_stop_looser_than_the_stored_stop():
    """Monotonic guard, with a stored stop that is valid for the protection policy (below entry for LONG)."""
    svc = _svc()
    stored = _rec(5, stop_loss=Decimal("99"))
    svc._apply_new_index({KEY: [stored]})
    # candidate 101 * 0.95 = 95.95 is looser than the stored 99, so nothing is emitted
    assert asyncio.run(svc.strategy_engine.evaluate(stored, {"high": "101", "low": "100", "close": "100", "ts": 1})) == []
    # 110 * 0.95 = 104.5 is better than 99, so it is emitted
    actions = asyncio.run(svc.strategy_engine.evaluate(stored, {"high": "110", "low": "109", "close": "109", "ts": 2}))
    assert [a.new_sl for a in actions] == [Decimal("104.50")]
