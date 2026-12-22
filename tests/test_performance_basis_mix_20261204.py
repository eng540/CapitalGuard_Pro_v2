"""Audit 2026-12-04: the closed-trade aggregate mixes old last-exit rows with volume-weighted rows; the mix is reported."""
from datetime import datetime, timezone
from decimal import Decimal

from capitalguard.application.services.performance_service import PerformanceService
from capitalguard.domain.entities import UserType
from capitalguard.infrastructure.db.models import UserTrade, UserTradeStatusEnum
from capitalguard.infrastructure.db.performance_repository import PerformanceRepository
from capitalguard.infrastructure.db.repository import UserRepository
from capitalguard.interfaces.telegram.ui_texts import PortfolioViews


def _mk(s, uid, ref, pnl, basis):
    s.add(UserTrade(user_id=uid, public_ref=ref, asset="BTCUSDT", side="LONG", entry=Decimal("100"), stop_loss=Decimal("95"),
                    targets=[{"price": "110", "close_percent": 100}], status=UserTradeStatusEnum.CLOSED,
                    activated_at=datetime.now(timezone.utc), pnl_percentage=Decimal(pnl), pnl_basis=basis))


def test_report_counts_each_basis_and_card_says_when_old_rows_are_included(db_session):
    u = UserRepository(db_session).find_or_create(telegram_id=9100120, user_type=UserType.ANALYST, first_name="Mix")
    _mk(db_session, u.id, "MIX-1", "15.0000", "WEIGHTED_EXITS")
    _mk(db_session, u.id, "MIX-2", "20.0000", None)               # legacy row, last exit only
    _mk(db_session, u.id, "MIX-3", "-11.0000", "EXITS_INCOMPLETE")
    db_session.flush()
    rep = PerformanceService(PerformanceRepository).get_trader_performance_report(db_session, u.id)
    assert (rep["weighted_trades"], rep["legacy_trades"], rep["incomplete_trades"]) == (1, 1, 1) and rep["total_trades"] == 2  # incomplete outside denominator
    note = PortfolioViews._basis_note(rep)
    assert "تشمل 1 صفقة أقدم" in note and "و1 موزونة بالحجم" in note and "خارج الملخص والمقام" in note
    assert PortfolioViews._basis_note({"weighted_trades": 3, "legacy_trades": 0, "incomplete_trades": 0}) == ""
