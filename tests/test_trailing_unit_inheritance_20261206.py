"""#496 follow-up: full trigger rebuild inherits the source recommendation's trailing unit
(a surviving mutation reset it to None)."""
from decimal import Decimal as D

from capitalguard.infrastructure.db.models import Recommendation, RecommendationStatusEnum
from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository
from tests.test_reconcile_independent_session import registry  # noqa: F401


def test_rebuild_inherits_profit_stop_trailing_unit(registry):
    s = registry()
    user = UserRepository(s).find_or_create(telegram_id=993001, first_name="T")
    rec = Recommendation(analyst_id=user.id, asset="BTCUSDT", side="LONG", entry=D("100"),
                         stop_loss=D("90"), targets=[{"price": "110", "close_percent": 100}],
                         status=RecommendationStatusEnum.ACTIVE, market="Futures",
                         profit_stop_trailing_value=D("1.5"), profit_stop_trailing_unit="PERCENT")
    s.add(rec)
    s.commit()
    data = RecommendationRepository().list_all_active_triggers_data(s)
    row = next(d for d in data if d["id"] == rec.id)
    assert row["profit_stop_trailing_unit"] == "PERCENT"
    assert row["profit_stop_trailing_value"] == D("1.5")


def test_rebuild_trade_row_inherits_source_trailing_unit(registry):
    """#498 review follow-up: a tracked trade whose source rec carries unit PERCENT shows
    PERCENT on the full-rebuild trade row (kills the trade-row reset mutation)."""
    from capitalguard.infrastructure.db.models import UserTrade, UserTradeStatus as UTS
    s = registry()
    analyst = UserRepository(s).find_or_create(telegram_id=993002, first_name="T")
    trader = UserRepository(s).find_or_create(telegram_id=993003, first_name="U")
    rec = Recommendation(analyst_id=analyst.id, asset="BTCUSDT", side="LONG", entry=D("100"),
                         stop_loss=D("90"), targets=[{"price": "110", "close_percent": 100}],
                         status=RecommendationStatusEnum.ACTIVE, market="Futures",
                         profit_stop_trailing_value=D("1.5"), profit_stop_trailing_unit="PERCENT")
    s.add(rec)
    s.flush()
    trade = UserTrade(user_id=trader.id, asset="BTCUSDT", side="LONG", entry=D("100"),
                      stop_loss=D("90"), targets=[{"price": "110", "close_percent": 100}],
                      status=UTS.ACTIVATED, source_recommendation_id=rec.id)
    s.add(trade)
    s.commit()
    data = RecommendationRepository().list_all_active_triggers_data(s)
    row = next(d for d in data if d["item_type"] == "user_trade" and d["id"] == trade.id)
    assert row["profit_stop_trailing_unit"] == "PERCENT"
    assert row["profit_stop_trailing_value"] == D("1.5")
