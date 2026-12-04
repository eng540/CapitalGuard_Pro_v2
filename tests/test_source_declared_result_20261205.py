"""Audit P1-3: the source's declared result is stored apart from the simulated one and compared without being copied."""
from datetime import datetime, timezone
from decimal import Decimal

import pytest
from sqlalchemy.exc import IntegrityError

from capitalguard.application.services.result_views import compare_source_vs_simulation
from capitalguard.domain.entities import UserType
from capitalguard.infrastructure.db.models import SourceDeclaredResult, UserTrade, UserTradeStatusEnum
from capitalguard.infrastructure.db.repository import UserRepository


def _trade(s, tid, ref):
    u = UserRepository(s).find_or_create(telegram_id=tid, user_type=UserType.ANALYST, first_name="Src")
    t = UserTrade(user_id=u.id, public_ref=ref, asset="BTCUSDT", side="LONG", entry=Decimal("100"), stop_loss=Decimal("95"),
                  targets=[{"price": "110", "close_percent": 100}], status=UserTradeStatusEnum.CLOSED, activated_at=datetime.now(timezone.utc),
                  close_price=Decimal("103"), pnl_percentage=Decimal("3"), pnl_basis="WEIGHTED_EXITS")
    s.add(t)
    s.flush()
    return t


def test_source_result_is_separate_and_comparison_keeps_both(db_session):
    t = _trade(db_session, 9100140, "SRC-1")
    db_session.add(SourceDeclaredResult(user_trade_id=t.id, exit_price=Decimal("105"), return_pct=Decimal("5"), closed_by="MANUAL"))
    db_session.flush()
    row = db_session.query(SourceDeclaredResult).filter_by(user_trade_id=t.id).one()
    c = compare_source_vs_simulation({"exit_price": row.exit_price, "return_pct": row.return_pct, "closed_by": row.closed_by},
                                     {"exit_price": t.close_price, "return_pct": t.pnl_percentage, "closed_by": "AUTO"})
    assert c["status"] == "DIFFERENT" and t.pnl_percentage == Decimal("3") and t.close_price == Decimal("103")  # simulation untouched


def test_one_declared_result_per_trade(db_session):
    t = _trade(db_session, 9100141, "SRC-2")
    db_session.add(SourceDeclaredResult(user_trade_id=t.id, return_pct=Decimal("1")))
    db_session.flush()
    db_session.add(SourceDeclaredResult(user_trade_id=t.id, return_pct=Decimal("2")))
    with pytest.raises(IntegrityError):
        db_session.flush()
