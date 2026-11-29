"""F-76: a cancelled user trade is shown as CANCELLED, never as PENDING/ACTIVE and never with a PnL or exit."""
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest

from capitalguard.domain.entities import RecommendationStatus
from capitalguard.infrastructure.db.models import UserTradeStatusEnum
from capitalguard.infrastructure.db.repository import RecommendationRepository as R
from capitalguard.interfaces.telegram.ui_texts import _build_status_dashboard


def _trade(status):
    return SimpleNamespace(
        id=7, user_id=3, asset="TESTBTCUSDT", side="LONG", entry=Decimal("100"), stop_loss=Decimal("90"),
        targets=[{"price": "110", "close_percent": 100}], status=status, created_at=datetime.now(timezone.utc),
        closed_at=None, close_price=None, user=None, public_ref="TRD-T7", trader_sequence=None,
        watched_channel=None, source_recommendation=None, source_recommendation_id=None, source_type=None,
        pnl_percentage=None, activated_at=None, events=[],
    )


def test_normalizer_knows_cancelled():
    assert R.normalize_user_trade_status("CANCELLED") is UserTradeStatusEnum.CANCELLED
    assert R.normalize_user_trade_status(UserTradeStatusEnum.CANCELLED) is UserTradeStatusEnum.CANCELLED


def test_cancelled_trade_never_loads_as_a_live_trigger_state():
    e = R._to_entity_from_user_trade(_trade(UserTradeStatusEnum.CANCELLED))
    assert e is not None
    assert e.status is RecommendationStatus.CLOSED
    assert e.status not in (RecommendationStatus.PENDING, RecommendationStatus.ACTIVE)
    assert getattr(e, "display_status", None) == "CANCELLED"


def test_other_statuses_unchanged_and_without_display_status():
    pend = R._to_entity_from_user_trade(_trade(UserTradeStatusEnum.PENDING_ACTIVATION))
    closed = R._to_entity_from_user_trade(_trade(UserTradeStatusEnum.CLOSED))
    assert pend.status is RecommendationStatus.PENDING and getattr(pend, "display_status", None) is None
    assert closed.status is RecommendationStatus.CLOSED and getattr(closed, "display_status", None) is None


def test_dashboard_for_cancelled_has_no_pnl_or_exit():
    txt = _build_status_dashboard(R._to_entity_from_user_trade(_trade(UserTradeStatusEnum.CANCELLED)))
    assert "CANCELLED" in txt
    assert "TRADE CLOSED" not in txt and "Result" not in txt and "Exit" not in txt


def test_dashboard_for_closed_is_still_the_closed_view():
    txt = _build_status_dashboard(R._to_entity_from_user_trade(_trade(UserTradeStatusEnum.CLOSED)))
    assert "TRADE CLOSED" in txt
