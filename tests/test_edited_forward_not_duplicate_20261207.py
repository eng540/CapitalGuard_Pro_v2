"""M0: a re-forward of a post that was EDITED after registration is a new observation of the new text, never a DUPLICATE
that shows the old reading as current. A re-forward of unchanged text stays a DUPLICATE."""
from datetime import timedelta

from sqlalchemy import select

from capitalguard.application.services.historical_forwarding_service import (
    ForwardedMessageInput, HistoricalForwardingService)
from capitalguard.infrastructure.db.models import HistoricalMessageRevision, HistoricalSignal
from tests.test_historical_forwarding_auto_progression import SOURCE_TIME, FakeProvider, _ai_record, _auto_batch, _candles

TEXT = "#BTCUSDT LONG Entry 100 Stop 90 TP1 110 Futures"
EDITED = TEXT.replace("110", "120")


def _registered(db_session):
    """A post that was read, became evidence and a replayed signal, carrying its real content hash."""
    batch, receipt, revision, _ = _auto_batch(db_session, raw_text=TEXT, ai_record=_ai_record())
    real = HistoricalForwardingService._source_content_hash(TEXT, {})
    receipt.content_hash = real
    revision.content_hash = real
    db_session.flush()
    HistoricalForwardingService().auto_progress_canonical_batch(
        db_session, batch_id=batch.id, replay_end=SOURCE_TIME + timedelta(minutes=10), limit=3,
        provider=FakeProvider(_candles(high=111)))
    return batch


def _forward(db_session, batch, text, n, edit=None):
    from capitalguard.application.services.historical_signal_service import HistoricalSignalService
    svc = HistoricalForwardingService()
    meta = dict(batch.metadata_json or {})  # the same canonical auto-batch provenance the direct forward handler opens
    meta.update(expected_source_chat_id=-1007001, max_records=500)
    b = HistoricalSignalService().create_import_batch(
        db_session, source_kind=batch.source_kind, manifest=[], channel_catalog_id=batch.channel_catalog_id,
        requested_by_user_id=77, metadata=meta)
    b.status = "STAGING"
    db_session.flush()
    return svc.stage_message(db_session, batch_id=b.id, message=ForwardedMessageInput(
        receiver_chat_id=701, receiver_message_id=8100 + n, forwarding_user_id=77, source_chat_id=-1007001,
        source_message_id=7001, source_origin_type="CHANNEL", source_message_timestamp=SOURCE_TIME,
        source_edit_date=edit, raw_text=text, metadata={"source_title": "x"})), b


def test_unchanged_reforward_is_still_a_duplicate(db_session):
    batch = _registered(db_session)
    receipt, _ = _forward(db_session, batch, TEXT, 1)
    assert receipt.validation_status == "DUPLICATE"
    assert receipt.metadata_json["duplicate_resolution"]["canonical_signal"] is not None


def test_edited_reforward_is_a_new_observation_not_a_duplicate(db_session):
    batch = _registered(db_session)
    receipt, _ = _forward(db_session, batch, EDITED, 2, edit=SOURCE_TIME + timedelta(minutes=5))
    assert receipt.validation_status == "STAGED"
    assert "duplicate_resolution" not in (receipt.metadata_json or {})


def test_the_same_edit_forwarded_twice_is_a_duplicate_the_second_time(db_session):
    batch = _registered(db_session)
    first, _ = _forward(db_session, batch, EDITED, 3, edit=SOURCE_TIME + timedelta(minutes=5))
    from capitalguard.application.services.historical_message_foundation_service import HistoricalMessageFoundationService
    HistoricalMessageFoundationService().record_receipt(db_session, receipt=first)
    db_session.flush()
    second, _ = _forward(db_session, batch, EDITED, 4, edit=SOURCE_TIME + timedelta(minutes=5))
    assert second.validation_status == "DUPLICATE"


def test_the_edited_forward_keeps_the_original_revision_and_signal_intact(db_session):
    batch = _registered(db_session)
    before = db_session.execute(select(HistoricalSignal.id, HistoricalSignal.targets)).all()
    receipt, b = _forward(db_session, batch, EDITED, 5, edit=SOURCE_TIME + timedelta(minutes=5))
    from capitalguard.application.services.historical_message_foundation_service import HistoricalMessageFoundationService
    HistoricalMessageFoundationService().record_receipt(db_session, receipt=receipt)
    db_session.flush()
    after = db_session.execute(select(HistoricalSignal.id, HistoricalSignal.targets)).all()
    assert before == after, "the original signal is untouched by the edit"
    hashes = {r.content_hash for r in db_session.execute(select(HistoricalMessageRevision)).scalars()}
    assert HistoricalForwardingService._source_content_hash(TEXT, {}) in hashes
    assert HistoricalForwardingService._source_content_hash(EDITED, {}) in hashes


def test_the_edited_post_enters_auto_progression_as_its_own_item_not_a_duplicate(db_session):
    from capitalguard.application.services.historical_message_foundation_service import HistoricalMessageFoundationService
    batch = _registered(db_session)
    receipt, b = _forward(db_session, batch, EDITED, 6, edit=SOURCE_TIME + timedelta(minutes=5))
    HistoricalMessageFoundationService().record_receipt(db_session, receipt=receipt)
    n_before = len(db_session.execute(select(HistoricalSignal.id)).all())
    out = HistoricalForwardingService().auto_progress_canonical_batch(
        db_session, batch_id=b.id, replay_end=SOURCE_TIME + timedelta(minutes=10), limit=3,
        provider=FakeProvider(_candles(high=121)))
    assert out["status"] != "BLOCKED", "the edited receipt enters the same auto-progression as a first forward"
    assert len(out["items"]) == 1 and out["duplicate_count"] == 0
