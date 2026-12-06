"""F-61: an oversized web intake text is rejected visibly, never silently cut and read."""
from capitalguard.application.services.historical_web_intake_service import HistoricalWebIntakeService
from capitalguard.domain.entities import UserType
from capitalguard.infrastructure.db.models import HistoricalForwardReceipt
from capitalguard.infrastructure.db.repository import UserRepository
from sqlalchemy import select


def test_oversized_text_is_rejected_not_truncated_and_claims_nothing(db_session):
    user = UserRepository(db_session).find_or_create(telegram_id=940061, user_type=UserType.ANALYST, first_name="F61")
    svc = HistoricalWebIntakeService()
    ok_text = "#BTCUSDT LONG\nEntry: 100\nSL: 95\nTP1: 105"
    big = ok_text + "\n" + ("x" * (svc.MAX_TEXT_LENGTH + 10))
    result = svc.create_batch(
        db_session, requested_by_user_id=user.id, source_kind="MANUAL_ADMIN_IMPORT", input_mode="PASTE",
        items=[
            {"item_key": "ok", "raw_text": ok_text, "source_chat_id": 5, "source_message_id": 6},
            {"item_key": "big", "raw_text": big},
        ],
    )
    batch = result["batch"]
    assert batch["rejected_records"] == 1 and batch["accepted_records"] == 1
    items = {i["item_key"]: i for i in batch["items"]}
    assert items["big"]["status"] == "REJECTED"
    assert "exceeds" in (items["big"].get("rejection_reason") or "")
    # F-61 provenance: ids typed into the web payload never become VERIFIED_PROVENANCE.
    assert items["ok"]["source_verification"] == "UNVERIFIED"
    assert items["ok"]["status"] != "REJECTED"


def test_text_at_the_limit_is_still_accepted(db_session):
    user = UserRepository(db_session).find_or_create(telegram_id=940062, user_type=UserType.ANALYST, first_name="F61b")
    svc = HistoricalWebIntakeService()
    text = "#BTCUSDT LONG\nEntry: 100\nSL: 95\nTP1: 105\n"
    text += "y" * (svc.MAX_TEXT_LENGTH - len(text))
    assert len(text) == svc.MAX_TEXT_LENGTH
    result = svc.create_batch(db_session, requested_by_user_id=user.id, source_kind="MANUAL_ADMIN_IMPORT",
                              input_mode="PASTE", items=[{"item_key": "edge", "raw_text": text}])
    assert result["batch"]["rejected_records"] == 0


def test_limit_value_is_fifty_thousand():
    assert HistoricalWebIntakeService.MAX_TEXT_LENGTH == 50_000


def test_rejected_item_creates_no_revision_or_projection_and_keeps_bounded_text(db_session):
    """Waffar #503 notes: the rejected item must never reach the foundation/semantic stages, and its
    receipt keeps only the first MAX_TEXT_LENGTH characters (bounded audit copy, not the full text)."""
    from unittest.mock import MagicMock
    user = UserRepository(db_session).find_or_create(telegram_id=940063, user_type=UserType.ANALYST, first_name="F61c")
    svc = HistoricalWebIntakeService()
    svc.message_foundation = MagicMock()
    svc.semantic_service = MagicMock()
    svc.message_foundation.record_receipt.return_value = MagicMock(id=1)
    big = "z" * (svc.MAX_TEXT_LENGTH + 500)
    result = svc.create_batch(db_session, requested_by_user_id=user.id, source_kind="MANUAL_ADMIN_IMPORT",
                              input_mode="PASTE", items=[{"item_key": "big", "raw_text": big}])
    assert result["batch"]["rejected_records"] == 1
    svc.message_foundation.record_receipt.assert_not_called()
    svc.semantic_service.materialize_revision.assert_not_called()
    receipt = db_session.execute(select(HistoricalForwardReceipt).where(
        HistoricalForwardReceipt.batch_id == result["batch"]["id"])).scalar_one()
    assert receipt.validation_status == "REJECTED"
    assert len(receipt.raw_text) == svc.MAX_TEXT_LENGTH
