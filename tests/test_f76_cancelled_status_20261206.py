# tests/test_f76_cancelled_status_20261206.py
"""F-76: a CANCELLED user trade must survive status normalization and entity mapping.

Before the fix, normalize_user_trade_status mapped the string "CANCELLED" to
CLOSED via the unknown-status fallback, and _to_entity_from_user_trade mapped
the enum member to PENDING. Removing either branch fails the tests below.
"""
from decimal import Decimal

from capitalguard.domain.entities import RecommendationStatus as RecommendationStatusEntity
from capitalguard.infrastructure.db.models import UserTrade, UserTradeStatusEnum
from capitalguard.infrastructure.db.repository import RecommendationRepository

D = Decimal


def test_normalize_accepts_cancelled_string():
    assert RecommendationRepository.normalize_user_trade_status("CANCELLED") is UserTradeStatusEnum.CANCELLED
    assert RecommendationRepository.normalize_user_trade_status("cancelled") is UserTradeStatusEnum.CANCELLED


def test_normalize_passes_enum_member_through():
    assert RecommendationRepository.normalize_user_trade_status(UserTradeStatusEnum.CANCELLED) is UserTradeStatusEnum.CANCELLED


def test_normalize_unknown_still_falls_back_to_closed():
    assert RecommendationRepository.normalize_user_trade_status("GARBAGE") is UserTradeStatusEnum.CLOSED


def _cancelled_trade():
    return UserTrade(
        id=777,
        user_id=42,
        asset="BTCUSDT",
        side="LONG",
        entry=D("100"),
        stop_loss=D("90"),
        targets=[{"price": "110", "close_percent": 100.0}],
        status=UserTradeStatusEnum.CANCELLED,
        open_size_percent=D("100"),
    )


def test_entity_mapping_keeps_cancelled():
    entity = RecommendationRepository._to_entity_from_user_trade(_cancelled_trade())
    assert entity is not None
    assert entity.status is RecommendationStatusEntity.CANCELLED
