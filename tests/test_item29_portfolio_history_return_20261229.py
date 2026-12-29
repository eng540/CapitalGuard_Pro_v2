"""Item 29 (reviewer, 2026-12-29): the closed portfolio history showed
«العائد: غير متاح» for every closed analyst recommendation (6/6) while the
channel card, the export and the analyst record showed the return (exit
1549.87, -0.71%).  The history list read only final_pnl_percentage, which
only personal UserTrades carry; an analyst Recommendation has no return
column, so its history entity arrived with exit price and events but no
return at all.  The history read now attaches the one canonical recorded
result, and a row with no measurable result stays honestly unavailable.
"""
from decimal import Decimal

import pytest

from capitalguard.application.services.trade_service import TradeService
from capitalguard.domain.entities import UserType
from capitalguard.infrastructure.db.models import (
    Recommendation, RecommendationEvent, RecommendationStatusEnum)
from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository
from capitalguard.interfaces.telegram.keyboards import build_open_recs_keyboard


class _Price:
    async def get_cached_price(self, *a, **k):
        return None


def _closed_rec(analyst_id, asset, entry, stop, target, exit_price):
    return Recommendation(
        analyst_id=analyst_id,
        asset=asset,
        side="LONG",
        entry=Decimal(entry),
        stop_loss=Decimal(stop),
        targets=[{"price": target, "close_percent": 100.0}],
        status=RecommendationStatusEnum.CLOSED,
        market="Futures",
        exit_price=Decimal(exit_price) if exit_price is not None else None,
    )


@pytest.mark.asyncio
async def test_closed_analyst_history_shows_recorded_return_and_keeps_unavailable_honest(db_session):
    analyst = UserRepository(db_session).find_or_create(
        telegram_id=290129, first_name="Item29Analyst", user_type=UserType.ANALYST)
    analyst.is_active = True
    # The reviewer's shape: exit 1549.87 with a -0.71% recorded return.
    measured = _closed_rec(analyst.id, "ETHUSDT", "1560.96", "1540", "1600", "1549.87")
    # Closed with no exit price and no events: no measurable result exists.
    unmeasured = _closed_rec(analyst.id, "BTCUSDT", "60000", "59000", "61000", None)
    # Administratively closed WITH an exit price on the row: the recorded
    # result exclusion must win over last-exit derivation, so this row
    # stays «غير متاح» and never shows a derived market return.
    admin = _closed_rec(analyst.id, "SOLUSDT", "100", "90", "120", "110")
    db_session.add_all([measured, unmeasured, admin])
    db_session.flush()
    db_session.add(RecommendationEvent(
        recommendation_id=admin.id, event_type="ADMINISTRATIVE_CLOSE",
        event_data={"reason": "PRIOR_SPOT_FEED_OUTAGE", "market_result": False}))
    db_session.commit()

    service = TradeService(repo=RecommendationRepository(), notifier=None,
                           market_data_service=None, price_service=None,
                           creation_service=None, lifecycle_service=None)
    history = service.get_history_for_user(db_session, str(analyst.telegram_user_id))
    assert len(history) == 3
    by_asset = {item.asset.value: item for item in history}
    assert by_asset["ETHUSDT"].pnl_percentage == pytest.approx(-0.71, abs=0.005)
    assert not hasattr(by_asset["BTCUSDT"], "pnl_percentage")
    assert not hasattr(by_asset["SOLUSDT"], "pnl_percentage")

    kb = await build_open_recs_keyboard(history, 1, _Price(), "history")
    texts = " ".join(b.text for row in kb.inline_keyboard for b in row)
    assert "-0.71%" in texts and "1549.87" in texts
    # Both the unmeasured and the administratively closed rows keep the
    # honest label; no derived +10% leaks for the administrative close.
    assert texts.count("العائد: غير متاح") == 2
    assert "+10.00%" not in texts and "10.00%" not in texts
