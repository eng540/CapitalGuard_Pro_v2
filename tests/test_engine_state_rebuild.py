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
    # give 119.70, a LOOSER stop than the one already earned.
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
