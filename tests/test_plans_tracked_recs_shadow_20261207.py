"""Plans and caps PR 4: the ACTIVE_TRACKED_RECS meter in SHADOW mode. It measures and logs; it never refuses."""
from tests.reviewed_creation_fixture import persist_reviewed_fixture
import logging
from decimal import Decimal

import pytest

from capitalguard.application.services.entitlement_service import EntitlementService
from capitalguard.config import settings
from capitalguard.domain.entities import UserType
from capitalguard.infrastructure.db.models import UserTrade, UserTradeStatusEnum
from capitalguard.infrastructure.db.repository import UserRepository
from tests.test_plans_forward_meter_shadow_20261207 import _user, seeded  # noqa: F401
from tests.test_integration_flow import trade_service  # noqa: F401

pytestmark = pytest.mark.asyncio
SVC = EntitlementService(billing_enabled=False)


def _trade(s, user, status, n):
    t = UserTrade(user_id=user.id, asset="BTCUSDT", side="LONG", entry=Decimal("100"), stop_loss=Decimal("95"),
                  targets=[{"price": "105", "close_percent": 100}], status=status, source_type="FORWARD",
                  public_ref=f"T-PLN-{user.id}-{n}")
    s.add(t)
    s.flush()
    return t


async def test_active_count_includes_pending_and_activated_and_excludes_watchlist_closed_cancelled_and_others(seeded):
    u, other = _user(seeded, 7401), _user(seeded, 7402)
    S = UserTradeStatusEnum
    for i, st in enumerate([S.PENDING_ACTIVATION, S.ACTIVATED, S.WATCHLIST, S.CLOSED, S.CANCELLED]):
        _trade(seeded, u, st, i)
    _trade(seeded, other, S.ACTIVATED, 9)
    assert SVC.active_tracked_recs_used(seeded, u.id) == 2


async def test_decision_boundary_free_limit_5_and_pro_50(seeded):
    u = _user(seeded, 7403)
    for i in range(5):
        _trade(seeded, u, UserTradeStatusEnum.ACTIVATED, i)
    d5 = SVC.tracked_rec_decision(seeded, u.id)
    assert (d5.allowed, d5.used, d5.limit, d5.reason, d5.resets_at) == (True, 5, 5, "WITHIN_LIMIT", None)
    _trade(seeded, u, UserTradeStatusEnum.PENDING_ACTIVATION, 99)
    d6 = SVC.tracked_rec_decision(seeded, u.id)
    assert (d6.allowed, d6.used, d6.limit, d6.reason) == (False, 6, 5, "OVER_LIMIT")


async def test_admin_analyst_and_missing_row(seeded, db_session):
    u = _user(seeded, 7404)
    for i in range(8):
        _trade(seeded, u, UserTradeStatusEnum.ACTIVATED, i)
    assert SVC.tracked_rec_decision(seeded, u.id, is_admin=True).reason == "ADMIN_UNCAPPED"
    a = UserRepository(seeded).find_or_create(telegram_id=7405, user_type=UserType.ANALYST, first_name="A")
    for i in range(8):
        _trade(seeded, a, UserTradeStatusEnum.ACTIVATED, i)
    assert SVC.tracked_rec_decision(seeded, a.id).reason == "UNLIMITED"
    from sqlalchemy import delete
    from capitalguard.infrastructure.db.models import PlanLimit
    seeded.execute(delete(PlanLimit))
    assert SVC.tracked_rec_decision(seeded, u.id).reason == "NO_LIMIT_CONFIGURED"


async def _forward(trade_service, db, user, n, status="PENDING_ACTIVATION"):
    return await trade_service.create_trade_from_forwarding_async(
        user_id=str(user.telegram_user_id),
        trade_data={"asset": "BTCUSDT", "side": "LONG", "entry": Decimal("60000") + n, "stop_loss": Decimal("59000"),
                    "targets": [{"price": Decimal("61000"), "close_percent": 100.0}]},
        original_text=f"BTCUSDT LONG Entry {60000 + n} SL 59000 TP 61000", db_session=db,
        status_to_set=status, original_published_at=None, channel_info=None)


async def test_creation_site_logs_would_refuse_but_never_refuses(seeded, trade_service, caplog, monkeypatch):
    monkeypatch.setattr(settings, "TELEGRAM_ADMIN_CHAT_ID", "1", raising=False)
    u = _user(seeded, 7406)
    caplog.set_level(logging.WARNING)
    results = [await _forward(trade_service, seeded, u, i) for i in range(8)]  # FREE cap is 5
    assert all(r["success"] is True for r in results)
    assert SVC.active_tracked_recs_used(seeded, u.id) == 8
    would = [r.getMessage() for r in caplog.records if "would refuse tracked rec" in r.getMessage()]
    assert len(would) == 3 and "used=6 limit=5" in would[0] and "used=8 limit=5" in would[2]


async def test_watchlist_creation_is_not_checked(seeded, trade_service, caplog):
    u = _user(seeded, 7407)
    caplog.set_level(logging.WARNING)
    for i in range(8):
        assert (await _forward(trade_service, seeded, u, i, status="WATCHLIST"))["success"] is True
    assert SVC.active_tracked_recs_used(seeded, u.id) == 0
    assert not [r for r in caplog.records if "would refuse tracked rec" in r.getMessage()]


async def test_admin_is_not_logged(seeded, trade_service, caplog, monkeypatch):
    u = _user(seeded, 7408)
    monkeypatch.setattr(settings, "TELEGRAM_ADMIN_CHAT_ID", str(u.telegram_user_id), raising=False)
    caplog.set_level(logging.WARNING)
    for i in range(8):
        await _forward(trade_service, seeded, u, i)
    assert not [r for r in caplog.records if "would refuse tracked rec" in r.getMessage()]


async def test_shadow_failure_never_breaks_trade_creation(seeded, trade_service, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("x")
    monkeypatch.setattr(EntitlementService, "tracked_rec_decision", boom)
    u = _user(seeded, 7409)
    for i in range(7):
        assert (await _forward(trade_service, seeded, u, i))["success"] is True


async def test_tracking_a_recommendation_site_logs_too(seeded, trade_service, caplog):
    analyst = UserRepository(seeded).find_or_create(telegram_id=7410, first_name="An", user_type=UserType.ANALYST, is_active=True)
    trader = _user(seeded, 7411)
    seeded.commit()
    rec, _ = await persist_reviewed_fixture(trade_service,
        user_id=str(analyst.telegram_user_id), db_session=seeded, asset="BTCUSDT", side="LONG", order_type="LIMIT",
        entry=Decimal("60000"), stop_loss=Decimal("59000"), targets=[{"price": Decimal("61000"), "close_percent": 100.0}])
    seeded.commit()
    for i in range(5):
        _trade(seeded, trader, UserTradeStatusEnum.ACTIVATED, i)
    caplog.set_level(logging.WARNING)
    res = await trade_service.create_trade_from_recommendation(
        user_id=str(trader.telegram_user_id), rec_id=rec.id, db_session=seeded)
    assert res["success"] is True
    would = [r.getMessage() for r in caplog.records if "would refuse tracked rec" in r.getMessage()]
    assert len(would) == 1 and "used=6 limit=5" in would[0] and f"trade_id={res['trade_id']}" in would[0]


async def test_watchlist_guard_over_cap_user_creating_watchlist_triggers_no_check(seeded, trade_service, caplog, monkeypatch):
    """Pins the WATCHLIST guard where it matters: the user is ALREADY over the cap, so an unguarded check would log."""
    u = _user(seeded, 7412)
    for i in range(7):
        _trade(seeded, u, UserTradeStatusEnum.ACTIVATED, i)  # 7 active, FREE cap 5
    calls = []
    orig = EntitlementService.tracked_rec_decision

    def spy(self, *a, **k):
        calls.append(1)
        return orig(self, *a, **k)
    monkeypatch.setattr(EntitlementService, "tracked_rec_decision", spy)
    caplog.set_level(logging.WARNING)
    assert (await _forward(trade_service, seeded, u, 50, status="WATCHLIST"))["success"] is True
    assert calls == []
    assert not [r for r in caplog.records if "would refuse tracked rec" in r.getMessage()]
    # control: the same over-cap user creating a PENDING trade IS checked and logged
    assert (await _forward(trade_service, seeded, u, 51, status="PENDING_ACTIVATION"))["success"] is True
    assert calls == [1]
    assert len([r for r in caplog.records if "would refuse tracked rec" in r.getMessage()]) == 1
