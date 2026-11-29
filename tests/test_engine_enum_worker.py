"""Real ORM rows -> repository trigger builder (production rebuild path) -> real _symbol_worker -> lifecycle call."""
import asyncio
from decimal import Decimal

from capitalguard.application.services.alert_service import AlertService
from capitalguard.application.strategy.engine import StrategyEngine
from capitalguard.domain.entities import OrderType, RecommendationStatus, UserTradeStatus
from capitalguard.infrastructure.db.models import Recommendation, UserTrade
from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository


class _Life:
    def __init__(self):
        self.calls = []

    async def update_protective_sl_async(self, **kw):
        self.calls.append(("update_sl", kw["rec_id"], kw["user_id"], kw["new_sl"]))

    async def close_recommendation_async(self, **kw):
        self.calls.append(("close", kw["rec_id"]))

    async def process_user_trade_sl_hit_event(self, item_id, price):
        self.calls.append(("trade_sl_hit", item_id))


def _run(db_session, ticks=1):
    life = _Life()
    svc = AlertService(life, None, RecommendationRepository(), StrategyEngine(lifecycle_service=None))
    svc._triggers_lock = asyncio.Lock()
    items = RecommendationRepository().list_all_active_triggers_data(db_session)
    svc._apply_new_index({"BTCUSDT:Futures": [t for t in items if t["asset"] == "BTCUSDT"]})

    async def go():
        q = asyncio.Queue()
        q.put_nowait({"symbol": "BTCUSDT", "market": "Futures", "low": "118", "high": "120", "close": "119"})
        task = asyncio.ensure_future(svc._symbol_worker("BTCUSDT:Futures", q))
        await asyncio.wait_for(q.join(), 5)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(go())
    return life.calls, items


def _rec(db_session, user):
    rec = Recommendation(
        analyst_id=user.id, asset="BTCUSDT", side="LONG", entry=Decimal("100"), stop_loss=Decimal("95"),
        targets=[{"price": "200", "close_percent": 100}], status=RecommendationStatus.ACTIVE, order_type=OrderType.MARKET,
        profit_stop_mode="TRAILING", profit_stop_trailing_value=Decimal("5"), profit_stop_active=True,
    )
    db_session.add(rec)
    db_session.commit()
    db_session.refresh(rec)
    return rec


def test_real_rows_trailing_recommendation_updates_its_own_sl_through_worker(db_session):
    user = UserRepository(db_session).find_or_create(telegram_id=8811, first_name="An")
    rec = _rec(db_session, user)
    calls, items = _run(db_session)
    assert isinstance(items[0]["status"], RecommendationStatus)
    assert calls == [("update_sl", rec.id, str(user.telegram_user_id), Decimal("114.0"))], calls


def test_real_rows_user_trade_with_same_id_causes_no_recommendation_write(db_session):
    user = UserRepository(db_session).find_or_create(telegram_id=8812, first_name="An")
    other = UserRepository(db_session).find_or_create(telegram_id=8813, first_name="Tr")
    rec = _rec(db_session, user)
    trade = UserTrade(user_id=other.id, asset="BTCUSDT", side="LONG", entry=Decimal("100"), stop_loss=Decimal("95"),
                      targets=[{"price": "200", "close_percent": 100}], status=UserTradeStatus.ACTIVATED)
    db_session.add(trade)
    db_session.commit()
    calls, items = _run(db_session)
    assert {t["item_type"] for t in items} == {"recommendation", "user_trade"}
    assert calls == [("update_sl", rec.id, str(user.telegram_user_id), Decimal("114.0"))], calls
