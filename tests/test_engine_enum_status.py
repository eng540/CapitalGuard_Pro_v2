"""Engine status gate with the Enum members that production triggers carry (ORM -> builder -> engine)."""
import asyncio
from decimal import Decimal

from capitalguard.application.services.alert_service import AlertService
from capitalguard.application.strategy.engine import MoveSLAction, StrategyEngine
from capitalguard.domain.entities import RecommendationStatus, UserTradeStatus
from capitalguard.infrastructure.db.models import Recommendation, UserTrade
from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository

TICK = {"high": "120", "low": "118", "close": "119", "ts": 1}


def _rec_row(db_session, status):
    analyst = UserRepository(db_session).find_or_create(telegram_id=8801, first_name="An")
    rec = Recommendation(
        analyst_id=analyst.id, asset="BTCUSDT", side="LONG", entry=Decimal("100"), stop_loss=Decimal("95"),
        targets=[{"price": "200", "close_percent": 100}], status=status,
        order_type=__import__("capitalguard.domain.entities", fromlist=["OrderType"]).OrderType.MARKET,
        profit_stop_mode="TRAILING", profit_stop_trailing_value=Decimal("5"), profit_stop_active=True,
    )
    db_session.add(rec)
    db_session.commit()
    db_session.refresh(rec)
    return rec


def test_real_orm_recommendation_trigger_carries_enum_and_engine_acts(db_session):
    rec = _rec_row(db_session, RecommendationStatus.ACTIVE)
    trigger = AlertService(None, None, RecommendationRepository(), StrategyEngine(lifecycle_service=None)).build_trigger_data_from_orm(rec)
    assert isinstance(trigger["status"], RecommendationStatus)
    actions = asyncio.run(StrategyEngine(lifecycle_service=None).evaluate(trigger, TICK))
    assert len(actions) == 1 and isinstance(actions[0], MoveSLAction)
    assert actions[0].new_sl == Decimal("114.0")


def test_pending_enum_recommendation_still_gated_out(db_session):
    rec = _rec_row(db_session, RecommendationStatus.PENDING)
    trigger = AlertService(None, None, RecommendationRepository(), StrategyEngine(lifecycle_service=None)).build_trigger_data_from_orm(rec)
    assert asyncio.run(StrategyEngine(lifecycle_service=None).evaluate(trigger, TICK)) == []


def test_closed_enum_recommendation_gated_out():
    trig = {"id": 1, "status": RecommendationStatus.CLOSED, "side": "LONG", "entry": Decimal("100"), "stop_loss": Decimal("95"),
            "profit_stop_active": True, "profit_stop_mode": "TRAILING", "profit_stop_trailing_value": Decimal("5")}
    assert asyncio.run(StrategyEngine(lifecycle_service=None).evaluate(trig, TICK)) == []


def test_rebuild_index_initializes_enum_active_and_activated_only():
    e = StrategyEngine(lifecycle_service=None)
    e.rebuild_index([
        {"id": 1, "status": RecommendationStatus.ACTIVE, "entry": "100"},
        {"id": 2, "status": UserTradeStatus.ACTIVATED, "entry": "100"},
        {"id": 3, "status": RecommendationStatus.PENDING, "entry": "100"},
        {"id": 4, "status": UserTradeStatus.PENDING_ACTIVATION, "entry": "100"},
    ])
    assert sorted(e.serialize_state()["items"]) == ["1", "2"]
