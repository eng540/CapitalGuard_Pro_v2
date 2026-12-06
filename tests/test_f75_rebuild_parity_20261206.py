"""F-75: the full trigger rebuild must equal the incremental build for the protection fields.

Before the fix the rebuild wrote profit_stop_mode NONE for every tracked trade and
Decimal(0) for an unset price. Reverting either site fails a test below.
"""
from datetime import datetime, timezone
from decimal import Decimal as D
from unittest.mock import MagicMock

import capitalguard.application.services  # noqa: F401  import-cycle guard
from capitalguard.application.services.alert_service import AlertService
from capitalguard.infrastructure.db.models import Recommendation, UserTrade, UserTradeStatus
from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository

KEYS = (
    "profit_stop_mode", "profit_stop_price", "profit_stop_trailing_value",
    "profit_stop_trailing_unit", "profit_stop_active",
    "break_even_after_profit_pct", "break_even_buffer",
)


def _svc():
    return AlertService(lifecycle_service=MagicMock(), price_service=MagicMock(),
                        repo=RecommendationRepository(), strategy_engine=MagicMock())


def _user(db):
    u = UserRepository(db).find_or_create(telegram_id=777075, first_name="F75")
    u.is_active = True
    db.flush()
    return u


def _rec(db, u, **kw):
    r = Recommendation(analyst_id=u.id, asset="BTCUSDT", side="LONG", entry=D("100"), stop_loss=D("90"),
                       targets=[{"price": "120", "close_percent": 100.0}], market="Futures", **kw)
    db.add(r)
    db.flush()
    return r


def _trade(db, u, rec=None):
    t = UserTrade(user_id=u.id, asset="BTCUSDT", side="LONG", entry=D("100"), stop_loss=D("90"),
                  targets=[{"price": "120", "close_percent": 100.0}], status=UserTradeStatus.ACTIVATED,
                  source_recommendation_id=rec.id if rec else None)
    t.activated_at = datetime.now(timezone.utc)
    db.add(t)
    db.commit()
    return t


def _full(db, item_type, item_id):
    return next(d for d in RecommendationRepository().list_all_active_triggers_data(db)
                if d["item_type"] == item_type and d["id"] == item_id)


def test_tracked_trade_rebuild_inherits_source_protection_like_incremental(db_session):
    u = _user(db_session)
    r = _rec(db_session, u, profit_stop_mode="FIXED", profit_stop_price=D("110"), profit_stop_active=True,
              break_even_after_profit_pct=D("2"), break_even_buffer=D("0.5"))
    t = _trade(db_session, u, r)
    inc = _svc().build_trigger_data_from_orm(db_session.get(UserTrade, t.id))
    full = _full(db_session, "user_trade", t.id)
    assert full["profit_stop_mode"] == "FIXED"
    assert full["profit_stop_price"] == D("110")
    assert full["profit_stop_active"] is True
    assert full["break_even_after_profit_pct"] == D("2")
    for k in KEYS:
        assert full.get(k) == inc.get(k), k


def test_direct_trade_rebuild_keeps_none_like_incremental(db_session):
    u = _user(db_session)
    t = _trade(db_session, u, None)
    inc = _svc().build_trigger_data_from_orm(db_session.get(UserTrade, t.id))
    full = _full(db_session, "user_trade", t.id)
    assert full["profit_stop_mode"] == "NONE" and full["profit_stop_price"] is None
    for k in KEYS:
        assert full.get(k) == inc.get(k), k


def test_recommendation_without_protection_rebuilds_none_not_zero(db_session):
    u = _user(db_session)
    r = _rec(db_session, u)
    db_session.commit()
    inc = _svc().build_trigger_data_from_orm(db_session.get(Recommendation, r.id))
    full = _full(db_session, "recommendation", r.id)
    assert full["profit_stop_price"] is None
    assert full["profit_stop_trailing_value"] is None
    for k in ("profit_stop_mode", "profit_stop_price", "profit_stop_trailing_value", "profit_stop_active"):
        assert full[k] == inc[k], k
