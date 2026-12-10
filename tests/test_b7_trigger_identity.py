"""F-54: recommendation ids and user-trade ids are separate namespaces."""
import asyncio
from decimal import Decimal

from capitalguard.application.services.alert_service import AlertService
from capitalguard.application.strategy.engine import CloseAction, MoveSLAction, StrategyEngine


class _Life:
    def __init__(self):
        self.calls = []

    async def close_recommendation_async(self, **kw):
        self.calls.append(("close", kw["rec_id"], kw["user_id"]))

    async def update_sl_for_user_async(self, **kw):
        self.calls.append(("move_sl", kw["rec_id"], kw["user_id"]))


def _svc():
    s = AlertService.__new__(AlertService)
    s.lifecycle_service = _Life()
    s.strategy_engine = StrategyEngine(lifecycle_service=None)
    return s


REC = {"id": 5, "item_type": "recommendation", "user_id": "111", "status": "ACTIVE"}
TRADE = {"id": 5, "item_type": "user_trade", "user_id": "222", "status": "ACTIVATED"}


def test_find_user_ignores_same_numbered_user_trade():
    s = _svc()
    assert s._find_user_id_for_rec(5, [TRADE, REC]) == "111"
    assert s._find_user_id_for_rec(5, [TRADE]) is None


def test_dispatch_uses_recommendation_owner_when_ids_collide():
    s = _svc()
    asyncio.run(s._dispatch_actions([CloseAction(rec_id=5, price=Decimal("1"), reason="X")], [TRADE, REC]))
    assert s.lifecycle_service.calls == [("close", 5, "111")]


def test_action_for_user_trade_id_is_never_applied_to_a_recommendation():
    s = _svc()
    acts = [CloseAction(rec_id=5, price=Decimal("1"), reason="X")]
    asyncio.run(s._dispatch_actions(acts, [TRADE]))
    asyncio.run(s._dispatch_actions([MoveSLAction(rec_id=5, new_sl=Decimal("2"))], [TRADE]))
    assert s.lifecycle_service.calls == []


def test_user_trade_trigger_is_not_evaluated_by_recommendation_engine():
    s = _svc()
    trade = dict(TRADE, side="LONG", entry=Decimal("100"), stop_loss=Decimal("95"),
                 profit_stop_active=True, profit_stop_mode="TRAILING",
                 profit_stop_trailing_value=Decimal("5"))
    tick = {"high": "120", "low": "118", "close": "119", "ts": 1}
    acts = asyncio.run(s._evaluate_strategy_actions("BTC:Futures", [trade], tick))
    assert acts == []
    assert 5 not in s.strategy_engine._state


def test_recommendation_trigger_still_evaluated():
    s = _svc()
    rec = dict(REC, side="LONG", entry=Decimal("100"), stop_loss=Decimal("95"),
               profit_stop_active=True, profit_stop_mode="TRAILING",
               profit_stop_trailing_value=Decimal("5"))
    tick = {"high": "120", "low": "118", "close": "119", "ts": 1}
    acts = asyncio.run(s._evaluate_strategy_actions("BTC:Futures", [rec], tick))
    assert len(acts) == 1 and isinstance(acts[0], MoveSLAction) and acts[0].rec_id == 5


def test_dispatch_preserves_first_close_per_record_and_existing_close_priority():
    s = _svc()
    rec_b = dict(REC, id=6, user_id="333")
    actions = [MoveSLAction(rec_id=5, new_sl=Decimal("2")),
               CloseAction(rec_id=5, price=Decimal("1"), reason="FIRST"),
               CloseAction(rec_id=5, price=Decimal("3"), reason="DUPLICATE"),
               CloseAction(rec_id=6, price=Decimal("4"), reason="OTHER")]
    applied = []
    close = s.lifecycle_service.close_recommendation_async

    async def record_close(**kwargs):
        applied.append((kwargs["rec_id"], kwargs["exit_price"], kwargs["reason"]))
        await close(**kwargs)

    s.lifecycle_service.close_recommendation_async = record_close
    asyncio.run(s._dispatch_actions(actions, [REC, rec_b]))
    assert applied == [(5, Decimal("1"), "FIRST"), (6, Decimal("4"), "OTHER")]
    assert s.lifecycle_service.calls == [("close", 5, "111"), ("close", 6, "333")]
