"""Declared gap (item 5): a tracked-recommendation trade did not capture the arrival price. It now schedules the same set-once,
after-commit capture a forwarded trade uses, at the source recommendation's ORIGINAL publish time (created_at), on its market."""
from tests.reviewed_creation_fixture import persist_reviewed_fixture
from decimal import Decimal

import pytest

from capitalguard.application.services import creation_service as cs
from capitalguard.domain.entities import UserType
from capitalguard.infrastructure.db.models import UserTrade
from capitalguard.infrastructure.db.repository import UserRepository
from tests.test_plans_forward_meter_shadow_20261207 import _user, seeded  # noqa: F401
from tests.test_integration_flow import trade_service  # noqa: F401

pytestmark = pytest.mark.asyncio


async def _track(seeded, trade_service, n, market=None):
    analyst = UserRepository(seeded).find_or_create(telegram_id=7500 + n, first_name="An", user_type=UserType.ANALYST, is_active=True)
    trader = _user(seeded, 7600 + n)
    seeded.commit()
    kw = {}
    rec, _ = await persist_reviewed_fixture(trade_service,
        user_id=str(analyst.telegram_user_id), db_session=seeded, asset="BTCUSDT", side="LONG", order_type="LIMIT",
        entry=Decimal("60000"), stop_loss=Decimal("59000"), targets=[{"price": Decimal("61000"), "close_percent": 100.0}], **kw)
    from datetime import datetime, timezone
    from capitalguard.infrastructure.db.models import Recommendation
    row = seeded.get(Recommendation, rec.id)
    row.created_at = datetime(2026, 12, 7, 10, 0, tzinfo=timezone.utc)   # a distinct, older publish time
    if market is not None:
        row.market = market
    seeded.commit()
    rec = seeded.get(Recommendation, rec.id)
    res = await trade_service.create_trade_from_recommendation(user_id=str(trader.telegram_user_id), rec_id=rec.id, db_session=seeded)
    return rec, res


async def test_tracking_a_recommendation_schedules_the_arrival_capture_at_the_publish_time(seeded, trade_service, monkeypatch):
    seen = []
    monkeypatch.setattr(cs, "_schedule_arrival_after_commit", lambda *a: seen.append(a))
    rec, res = await _track(seeded, trade_service, 1)
    assert res["success"] is True and len(seen) == 1
    _s, tid, asset, market, post = seen[0]
    assert tid == res["trade_id"] and asset == "BTCUSDT" and market == "Futures" and post == rec.created_at


async def test_spot_source_is_captured_on_spot(seeded, trade_service, monkeypatch):
    seen = []
    monkeypatch.setattr(cs, "_schedule_arrival_after_commit", lambda *a: seen.append(a))
    _rec, res = await _track(seeded, trade_service, 2, market="Spot")
    assert res["success"] is True and len(seen) == 1 and seen[0][3] == "Spot"


async def test_a_refused_tracking_schedules_nothing(seeded, trade_service, monkeypatch):
    seen = []
    monkeypatch.setattr(cs, "_schedule_arrival_after_commit", lambda *a: seen.append(a))
    _rec, res = await _track(seeded, trade_service, 3)
    seen.clear()
    again = await trade_service.create_trade_from_recommendation(user_id=str(seeded.query(UserTrade).one().user.telegram_user_id), rec_id=_rec.id, db_session=seeded)
    assert again["success"] is False and seen == []


async def test_the_scheduled_capture_stores_once_and_never_overwrites(seeded, trade_service, monkeypatch):
    monkeypatch.setattr(cs, "_schedule_arrival_after_commit", lambda *a: None)
    rec, res = await _track(seeded, trade_service, 4)
    t = seeded.get(UserTrade, res["trade_id"])
    assert t.arrival_price is None
    n1 = cs._store_arrival_once(seeded, t.id, {"arrival_price": Decimal("111"), "arrival_source": "POST_TIME_CANDLE", "arrival_at": rec.created_at}, "Futures")
    n2 = cs._store_arrival_once(seeded, t.id, {"arrival_price": Decimal("222"), "arrival_source": "POST_TIME_CANDLE", "arrival_at": rec.created_at}, "Futures")
    seeded.commit(); seeded.expire_all()
    assert (n1, n2) == (1, 0) and seeded.get(UserTrade, t.id).arrival_price == Decimal("111")
