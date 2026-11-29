"""F-54 end to end through the real _symbol_worker: mixed rec/user-trade ids."""
import asyncio
from decimal import Decimal

from capitalguard.application.services.alert_service import AlertService, UserTradeStatusEnum
from capitalguard.application.strategy.engine import StrategyEngine

KEY = "BTCUSDT:Futures"


class _Life:
    def __init__(self):
        self.calls = []

    async def close_recommendation_async(self, **kw):
        self.calls.append(("close_recommendation", kw["rec_id"], kw["user_id"], kw.get("exit_price")))

    async def process_user_trade_sl_hit_event(self, item_id, price):
        self.calls.append(("user_trade_sl_hit", item_id, price))

    async def update_protective_sl_async(self, **kw):
        self.calls.append(("update_sl_recommendation", kw["rec_id"], kw["user_id"], kw["new_sl"]))


def _run(triggers):
    life = _Life()
    svc = AlertService(life, None, None, StrategyEngine(lifecycle_service=None))
    svc._triggers_lock = asyncio.Lock()
    svc.active_triggers[KEY] = triggers

    async def go():
        q = asyncio.Queue()
        q.put_nowait({"symbol": "BTCUSDT", "market": "Futures", "low": "118", "high": "120", "close": "119"})
        task = asyncio.ensure_future(svc._symbol_worker(KEY, q))
        await asyncio.wait_for(q.join(), 5)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(go())
    return life.calls, svc


REC = {"id": 5, "item_type": "recommendation", "user_id": "111", "status": "ACTIVE", "side": "LONG",
       "entry": Decimal("100"), "stop_loss": Decimal("95"), "targets": [], "asset": "BTCUSDT",
       "profit_stop_active": False, "processed_events": set()}
TRADE = {"id": 5, "item_type": "user_trade", "user_id": "222", "status": "ACTIVATED", "side": "LONG",
         "entry": Decimal("100"), "stop_loss": Decimal("95"), "targets": [], "asset": "BTCUSDT",
         "profit_stop_active": True, "profit_stop_mode": "TRAILING",
         "profit_stop_trailing_value": Decimal("5"), "processed_events": set()}


def test_user_trade_action_never_moves_same_numbered_recommendation():
    calls, _ = _run([REC, TRADE])
    assert calls == [], calls


def test_unrelated_user_trade_action_never_reaches_recommendation_methods():
    calls, _ = _run([dict(TRADE, id=77)])
    assert calls == [], calls


def test_user_trade_on_other_asset_does_not_corrupt_recommendation_engine_state():
    """Engine state is keyed by bare id: a user trade #5 on ETH must not change what
    recommendation #5 on BTC computes."""
    life = _Life()
    svc = AlertService(life, None, None, StrategyEngine(lifecycle_service=None))
    svc._triggers_lock = asyncio.Lock()
    eth_trade = dict(TRADE, asset="ETHUSDT")
    rec = dict(REC, profit_stop_active=True, profit_stop_mode="TRAILING",
               profit_stop_trailing_value=Decimal("5"))
    svc.active_triggers["ETHUSDT:Futures"] = [eth_trade]
    svc.active_triggers[KEY] = [rec]

    async def go():
        for key, payload in (
            ("ETHUSDT:Futures", {"symbol": "ETHUSDT", "market": "Futures", "low": "4900", "high": "5000", "close": "4950"}),
            (KEY, {"symbol": "BTCUSDT", "market": "Futures", "low": "118", "high": "120", "close": "119"}),
        ):
            q = asyncio.Queue()
            q.put_nowait(payload)
            task = asyncio.ensure_future(svc._symbol_worker(key, q))
            await asyncio.wait_for(q.join(), 5)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    asyncio.run(go())
    assert [c for c in life.calls if c[0] == "update_sl_recommendation" and c[1] == 5 and c[2] == "111"] == [
        ("update_sl_recommendation", 5, "111", Decimal("114.00"))
    ], life.calls


def test_recommendation_protection_still_works_through_worker():
    rec = dict(REC, profit_stop_active=True, profit_stop_mode="TRAILING",
               profit_stop_trailing_value=Decimal("5"))
    calls, _ = _run([rec])
    assert calls == [("update_sl_recommendation", 5, "111", Decimal("114.00"))]


def test_user_trade_core_event_path_is_unchanged():
    """Follower trades keep their own core SL/TP event path (not the strategy engine)."""
    trade = dict(TRADE, stop_loss=Decimal("119"), status=UserTradeStatusEnum.ACTIVATED)  # low 118 <= SL 119 -> SL hit for LONG
    calls, _ = _run([trade])
    assert calls == [("user_trade_sl_hit", 5, Decimal("119"))]
