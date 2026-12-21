"""Slice C (inventory 8-10): qualified stored ref or explicit absence, never fabricated.

No access/approval change: owner feed still requires the service key + active owner.
"""
import types
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from capitalguard.application.services.private_ledger_export import _row
from capitalguard.config import settings
from capitalguard.domain.entities import RecommendationStatus, UserTradeStatus, UserType
from capitalguard.infrastructure.db.models import (
    HistoricalImportBatch, PublicationDelivery, Recommendation, UserTrade, WebCommandAudit,
)
from capitalguard.infrastructure.db.repository import UserRepository
from capitalguard.interfaces.api.routers import webapp

NOW = datetime(2026, 12, 21, tzinfo=timezone.utc)


def _trade(public_ref):
    return types.SimpleNamespace(
        id=42, public_ref=public_ref, asset="BTCUSDT", side="LONG", market="Futures",
        entry=Decimal(100), stop_loss=Decimal(90), open_size_percent=Decimal(100),
        targets=[], status=UserTradeStatus.ACTIVATED, source_type="TRADER_LOG",
        source_recommendation=None, created_at=NOW, activated_at=NOW, closed_at=None,
        events=[], profit_stop_mode="NONE", profit_stop_active=False,
        profit_stop_trailing_value=None, break_even_after_profit_pct=None,
    )


def test_trade_read_model_never_fabricates_tr_ref():
    missing = webapp._serialize_trade_read_model(_trade(None))
    assert missing["public_ref"] is None and missing["display_ref"] is None
    blank = webapp._serialize_trade_read_model(_trade("  "))
    assert blank["public_ref"] is None and blank["display_ref"] is None
    stored = webapp._serialize_trade_read_model(_trade("USR-000001/T-0007"))
    assert stored["public_ref"] == stored["display_ref"] == "USR-000001/T-0007"


def test_live_position_ref_is_stored_or_explicitly_absent():
    ent = types.SimpleNamespace(
        id=42, asset=types.SimpleNamespace(value="BTCUSDT"), side=types.SimpleNamespace(value="LONG"),
        entry=types.SimpleNamespace(value=Decimal(100)), entry_activation_price=None,
        stop_loss=types.SimpleNamespace(value=Decimal(90)), targets=types.SimpleNamespace(values=[]),
        market="Futures", open_size_percent=100, created_at=None, unified_status="ACTIVE",
        display_ref="REC-42",  # fabricated upstream display value must not be trusted here
    )
    out = webapp._serialize_live_position(ent, 101.0)
    assert out["public_ref"] is None and out["display_ref"] is None
    ent.public_ref = "TR-STORED"
    out = webapp._serialize_live_position(ent, 101.0)
    assert out["public_ref"] == out["display_ref"] == "TR-STORED"


def test_private_ledger_row_never_fabricates_legacy_ref():
    record = types.SimpleNamespace(
        id=42, public_ref=None, asset="BTCUSDT", side="LONG", market="Spot",
        status=RecommendationStatus.CLOSED, entry=Decimal(100),
        open_size_percent=Decimal(0), created_at=NOW, closed_at=NOW,
    )
    row = _row(record, status_bucket="CLOSED", exit_price=None, value=None, basis=None, reason="NO_RESULT")
    assert row["ref"] is None
    record.public_ref = "REC-STORED"
    row = _row(record, status_bucket="CLOSED", exit_price=None, value=None, basis=None, reason="NO_RESULT")
    assert row["ref"] == "REC-STORED"


@pytest.mark.asyncio
async def test_operations_feed_uses_stored_refs_or_absence(db_session, monkeypatch):
    owner = UserRepository(db_session).find_or_create(
        telegram_id=49001, user_type=UserType.TRADER, is_active=True)
    rec_missing = Recommendation(
        analyst_id=owner.id, status=RecommendationStatus.ACTIVE, market="Spot",
        asset="ETHUSDT", entry=Decimal(100), side="LONG", stop_loss=Decimal(90),
        targets=[{"price": "110", "percentage": 100}], created_at=NOW)
    rec_stored = Recommendation(
        analyst_id=owner.id, public_ref="REC-STORED-1", status=RecommendationStatus.ACTIVE,
        market="Spot", asset="BTCUSDT", entry=Decimal(100), side="LONG",
        stop_loss=Decimal(90), targets=[{"price": "110", "percentage": 100}], created_at=NOW)
    batch = HistoricalImportBatch(
        batch_ref="HB-STORED-1", source_kind="FORWARD", status="DRY_RUN",
        manifest_hash="a" * 64, total_records=0, accepted_records=0, rejected_records=0)
    db_session.add_all([rec_missing, rec_stored, batch])
    db_session.flush()
    db_session.add_all([
        PublicationDelivery(recommendation_id=rec_missing.id, telegram_channel_id=-1,
                            operation="CREATE", status="FAILED", idempotency_key="slice-c-1"),
        PublicationDelivery(recommendation_id=rec_stored.id, telegram_channel_id=-1,
                            operation="CREATE", status="FAILED", idempotency_key="slice-c-2"),
        WebCommandAudit(idempotency_key="slice-c-3", command_type="REVIEW",
                        actor_user_id=owner.id, target_type="HISTORICAL_IMPORT_BATCH",
                        target_id=batch.id, request_hash="b" * 64, status="COMPLETED",
                        response_json={}, created_at=NOW),
        WebCommandAudit(idempotency_key="slice-c-4", command_type="OTHER",
                        actor_user_id=owner.id, target_type="HISTORICAL_SIGNAL",
                        target_id=987654, request_hash="c" * 64, status="COMPLETED",
                        response_json={}, created_at=NOW),
    ])
    db_session.flush()

    @contextmanager
    def fake_scope():
        yield db_session

    monkeypatch.setattr(webapp, "session_scope", fake_scope)
    monkeypatch.setattr(settings, "API_KEY", "slice-c-key")
    monkeypatch.setattr(settings, "TELEGRAM_ADMIN_CHAT_ID", "49001")
    request = types.SimpleNamespace(headers={"authorization": "Bearer slice-c-key"})
    result = await webapp.get_operations_feed(49001, request)
    refs = {event["record_ref"] for event in result["events"]}
    assert refs == {None, "REC-STORED-1", "HB-STORED-1"}
    assert not any(isinstance(ref, str) and (ref.startswith("REC-") and ref != "REC-STORED-1"
                                             or ref.startswith("BATCH-")) for ref in refs)
