"""Audit 2026-12-04 phase 4: /ready exposes a count of single-fire trade events recorded twice for one trade."""
from decimal import Decimal

from capitalguard.domain.entities import UserType
from capitalguard.infrastructure.db.models import UserTrade, UserTradeEvent, UserTradeStatusEnum
from capitalguard.infrastructure.db.repository import UserRepository
from capitalguard.interfaces.api.main import _count_duplicate_events


def test_counts_only_repeated_single_fire_events(db_session):
    u = UserRepository(db_session).find_or_create(telegram_id=9100130, user_type=UserType.ANALYST, first_name="Dup")
    t = UserTrade(user_id=u.id, public_ref="DUP-1", asset="BTCUSDT", side="LONG", entry=Decimal("100"), stop_loss=Decimal("95"),
                  targets=[{"price": "110", "close_percent": 100}], status=UserTradeStatusEnum.ACTIVATED)
    db_session.add(t)
    db_session.flush()
    assert _count_duplicate_events(db_session) == 0
    for et in ("ACTIVATED", "TP1_HIT", "TP1_HIT", "SL_UPDATED", "SL_UPDATED", "PARTIAL"):
        db_session.add(UserTradeEvent(user_trade_id=t.id, event_type=et, event_data={}))
    db_session.flush()
    assert _count_duplicate_events(db_session) == 1  # TP1_HIT twice; repeatable SL_UPDATED does not count
