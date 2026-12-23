from datetime import datetime, timedelta, timezone
import logging
import pytest

from sqlalchemy import select

from capitalguard.application.services.historical_forwarding_service import ForwardedMessageInput, HistoricalForwardingService
from capitalguard.application.services.historical_message_foundation_service import HistoricalMessageFoundationService
from capitalguard.application.services.historical_semantic_materialization_service import HistoricalSemanticMaterializationService
from capitalguard.application.services.historical_signal_service import HistoricalSignalService
from capitalguard.application.services.historical_market_replay_service import MarketCandle
from capitalguard.infrastructure.db.models import (
    ChannelCatalog,
    HistoricalForwardReceipt,
    HistoricalRecommendationDraft,
    HistoricalReplayRun,
    HistoricalSignal,
    HistoricalSignalEvidence,
    PublicationDelivery,
    Recommendation,
    UserTrade,
)

SOURCE_TIME = datetime(2025, 1, 1, 12, 0, tzinfo=timezone.utc)


class FakeProvider:
    def __init__(self, candles=None, error=None):
        self.candles = list(candles or [])
        self.error = error
        self.calls = 0

    def fetch(self, **kwargs):
        self.calls += 1
        if self.error:
            raise self.error
        return list(self.candles), "fake://historical-ohlcv"


def _candles(*, high=101, low=99):
    return [
        MarketCandle(
            asset="BTCUSDT",
            market="Futures",
            open_time=SOURCE_TIME + timedelta(minutes=5 * index),
            open=100,
            high=high,
            low=low,
            close=100,
            volume=1,
            data_source="FAKE",
        )
        for index in range(3)
    ]


def _ai_record(*, asset="BTCUSDT", side="LONG", entry="100", stop="90",
               targets=(("110", None),), market="FUTURES"):
    """The stored AI reading a production direct-forward receipt carries.

    Local interpreters were abolished (owner decision 2026-12-22 19:52):
    without this record the semantic projection is INCOMPLETE by contract
    (local candidates are evidence only, never a SUCCESS reading), so a
    complete-signal fixture must state the AI reading explicitly, exactly
    as the intake stores it under metadata_json["ai_routing"].
    """
    return {
        "mode": "SINGLE_TRUTH",
        "needs_review": False,
        "attempts": 1,
        "status": "PARSED",
        "reasons": [],
        "partial_reasons": [],
        "side_source": "STATED",
        "entry_kind": "SINGLE",
        "entries": [{"price": entry, "price_to": None, "pct": None}],
        "reading": {
            "asset": asset,
            "side": side,
            "entry": entry,
            "entry_high": None,
            "stop_loss": stop,
            "targets": [price for price, _pct in targets],
            "target_levels": [
                {"price": price, "price_to": None, "pct": pct} for price, pct in targets
            ],
            "market": market,
            "leverage": None,
            "stop_close": None,
        },
    }


def _auto_batch(db_session, *, raw_text, claim_status="CANONICAL", source_time=SOURCE_TIME, source_chat_id=-1007001, ai_record=None):
    catalog = ChannelCatalog(
        telegram_channel_id=source_chat_id,
        channel_code="AUTO-PROGRESSION",
        public_ref="AUTO-PROGRESSION",
        title="Canonical historical source",
        is_active=True,
    )
    db_session.add(catalog)
    db_session.flush()
    batch = HistoricalSignalService().create_import_batch(
        db_session,
        source_kind="TELEGRAM_FORWARD",
        manifest=[{"message_id": 7001}],
        channel_catalog_id=catalog.id,
        metadata={
            "mode": "AUTO",
            "source_chat_id": catalog.telegram_channel_id,
            "claim_status": claim_status,
            "canonical_channel_catalog_id": catalog.id,
            "discovery_source": "DIRECT_FORWARD",
        },
    )
    batch.status = "STAGING"
    batch.requested_by_user_id = 77
    batch.total_records = 1
    batch.accepted_records = 1
    receipt = HistoricalForwardReceipt(
        batch_id=batch.id,
        forwarding_user_id=77,
        receiver_chat_id=700,
        receiver_message_id=7001,
        source_chat_id=catalog.telegram_channel_id,
        source_message_id=7001,
        source_message_revision=0,
        source_origin_type="CHANNEL",
        source_message_timestamp=source_time,
        raw_text=raw_text,
        content_hash=HistoricalForwardingService._source_content_hash(raw_text, {}),  # the hash a real receipt of this text carries
        validation_status="STAGED",
        metadata_json={
            "event_kind": "INITIAL_SIGNAL",
            # Production direct forward: intake_mode + the stored AI reading.
            **({"intake_mode": "DIRECT_AUTO", "ai_routing": ai_record} if ai_record else {}),
        },
    )
    db_session.add(receipt)
    db_session.flush()
    revision = HistoricalMessageFoundationService().record_receipt(db_session, receipt=receipt)
    projection = HistoricalSemanticMaterializationService().materialize_revision(db_session, revision_id=revision.id)
    db_session.flush()
    return batch, receipt, revision, projection


def test_auto_progression_recovers_reused_revision_without_receipt_binding(db_session):
    batch, receipt, revision, projection = _auto_batch(db_session, raw_text="#BTCUSDT LONG Entry 100 Stop 90 TP1 110 Futures", ai_record=_ai_record())
    revision.receipt_id = receipt.id + 99999
    db_session.flush()
    result = HistoricalForwardingService().auto_progress_canonical_batch(
        db_session,
        batch_id=batch.id,
        replay_end=SOURCE_TIME + timedelta(minutes=10),
        limit=3,
        provider=FakeProvider(_candles(high=111)),
    )
    assert projection["status"] == "SUCCESS" and result["progressed"] == 1 and result["items"][0]["replay_status"] == "COMPLETED"


def test_canonical_complete_auto_progression_materializes_and_replays_without_live_entities(db_session):
    batch, receipt, revision, projection = _auto_batch(db_session, raw_text="#BTCUSDT LONG Entry 100 Stop 90 TP1 110 Futures", ai_record=_ai_record())
    assert projection["status"] == "SUCCESS"
    preview = HistoricalForwardingService().preview_batch(db_session, batch_id=batch.id)
    assert preview.manifest["records"][0]["metadata"]["source_message_timestamp"] == SOURCE_TIME.isoformat()
    provider = FakeProvider(_candles(high=111))
    result = HistoricalForwardingService().auto_progress_canonical_batch(
        db_session,
        batch_id=batch.id,
        replay_end=SOURCE_TIME + timedelta(minutes=10),
        limit=3,
        provider=provider,
    )
    assert result["progressed"] == 1 and result["failed"] == 0 and result["review_required"] == 0 and result["status"] == "COMPLETED"
    item = result["items"][0]
    assert item["status"] == "REPLAYED" and item["replay_status"] == "COMPLETED" and item["lifecycle_status"] == "CLOSED_TARGETS" and item["source_timestamp"] == SOURCE_TIME.isoformat()
    assert item["channel_message_classification"]["kind"] == "COMPLETE"
    assert result["channel_message_cohort"]["counts"] == {"COMPLETE": 1}
    assert provider.calls == 1 and batch.status == "EVIDENCE_INGESTED" and receipt.validation_status == "INGESTED" and receipt.evidence_id is not None and revision.evidence_id == receipt.evidence_id
    assert len(db_session.execute(select(HistoricalSignal)).scalars().all()) == 1 and len(db_session.execute(select(HistoricalReplayRun)).scalars().all()) == 1
    assert db_session.execute(select(Recommendation)).scalars().all() == [] and db_session.execute(select(UserTrade)).scalars().all() == [] and db_session.execute(select(PublicationDelivery)).scalars().all() == []


def test_unclaimed_source_is_replayable_without_becoming_trusted_or_live(db_session):
    batch, receipt, _, _ = _auto_batch(db_session, raw_text="#BTCUSDT LONG Entry 100 Stop 90 TP1 110 Futures", claim_status="UNCLAIMED", ai_record=_ai_record())
    result = HistoricalForwardingService().auto_progress_canonical_batch(
        db_session,
        batch_id=batch.id,
        replay_end=SOURCE_TIME + timedelta(minutes=10),
        limit=3,
        provider=FakeProvider(_candles()),
    )
    assert (
        result["status"] == "PARTIAL"
        and result["progressed"] == 1
        and result["failed"] == 0
        and result["partial"] == 1
    )
    assert result["items"][0]["replay_status"] == "REPLAY_PARTIAL"
    assert receipt.validation_status == "INGESTED" and len(db_session.execute(select(HistoricalSignalEvidence)).scalars().all()) == 1
    evidence = db_session.execute(select(HistoricalSignalEvidence)).scalars().all()[0]
    assert evidence.metadata_json["source_trust"] == "UNVERIFIED_FORWARD"
    signal = db_session.execute(select(HistoricalSignal)).scalars().all()[0]
    assert signal.trust_tier == "UNVERIFIED" and signal.eligible_for_ranking is False


def test_incomplete_semantic_projection_stays_review_required(db_session):
    batch, receipt, _, projection = _auto_batch(db_session, raw_text="#BTCUSDT LONG Entry 100")
    assert projection["status"] == "INCOMPLETE"
    result = HistoricalForwardingService().auto_progress_canonical_batch(
        db_session,
        batch_id=batch.id,
        replay_end=SOURCE_TIME + timedelta(minutes=10),
        limit=3,
        provider=FakeProvider(_candles()),
    )
    assert result["progressed"] == 0 and result["review_required"] == 1 and result["items"][0]["status"] == "REVIEW_REQUIRED" and receipt.validation_status == "STAGED" and db_session.execute(select(HistoricalSignal)).scalars().all() == []


def test_analysis_classification_persists_without_market_or_financial_writes(db_session):
    batch, receipt, _, _ = _auto_batch(db_session, raw_text="تحليل: السوق يتحرك بضعف")
    provider = FakeProvider(error=AssertionError("market provider must not be called"))
    service = HistoricalForwardingService()
    kwargs = {"batch_id": batch.id, "replay_end": SOURCE_TIME + timedelta(minutes=10), "provider": provider}
    first = service.auto_progress_canonical_batch(db_session, **kwargs)
    second = service.auto_progress_canonical_batch(db_session, **kwargs)
    assert provider.calls == 0 and first["progressed"] == 0
    assert first["channel_message_cohort"] == second["channel_message_cohort"]
    assert first["channel_message_cohort"]["counts"] == {"ANALYSIS_WITHOUT_NUMBERS": 1}
    assert receipt.metadata_json["channel_message_classification"]["kind"] == "ANALYSIS_WITHOUT_NUMBERS"
    stored_summary = batch.metadata_json["auto_progression"]
    assert "channel_message_cohort" not in stored_summary
    assert "channel_message_classification" not in stored_summary["items"][0]
    db_session.delete(receipt)
    db_session.flush()
    after_delete = service.auto_progress_canonical_batch(db_session, **kwargs)
    assert "channel_message_cohort" not in after_delete  # now no source-provenance or classified receipt remains
    assert db_session.execute(select(HistoricalSignal)).scalars().all() == []
    assert db_session.execute(select(HistoricalReplayRun)).scalars().all() == []


def test_provider_failure_preserves_evidence_and_g5_and_is_safe_to_retry(db_session):
    batch, receipt, _, _ = _auto_batch(db_session, raw_text="#BTCUSDT LONG Entry 100 Stop 90 TP1 110 Futures", ai_record=_ai_record())
    service = HistoricalForwardingService()
    first = service.auto_progress_canonical_batch(
        db_session,
        batch_id=batch.id,
        replay_end=SOURCE_TIME + timedelta(minutes=10),
        limit=3,
        provider=FakeProvider(error=RuntimeError("provider timeout")),
    )
    assert (
        first["progressed"] == 1
        and first["failed"] == 1
        and first["partial"] == 0
        and first["items"][0]["status"] == "REPLAY_FAILED"
        and "G5 evidence was preserved" in first["items"][0]["reason"]
    )
    assert receipt.validation_status == "INGESTED" and len(db_session.execute(select(HistoricalSignal)).scalars().all()) == 1 and db_session.execute(select(HistoricalReplayRun)).scalars().all() == []
    second = service.auto_progress_canonical_batch(
        db_session,
        batch_id=batch.id,
        replay_end=SOURCE_TIME + timedelta(minutes=10),
        limit=3,
        provider=FakeProvider(_candles()),
    )
    assert (
        second["items"][0]["status"] == "REPLAY_FAILED"
        and second["failed"] == 1
        and second["partial"] == 0
    )


def test_repeated_successful_job_is_idempotent(db_session):
    batch, _, _, _ = _auto_batch(db_session, raw_text="#BTCUSDT LONG Entry 100 Stop 90 TP1 110 Futures", ai_record=_ai_record())
    service = HistoricalForwardingService()
    provider = FakeProvider(_candles())
    kwargs = {"batch_id": batch.id, "replay_end": SOURCE_TIME + timedelta(minutes=10), "limit": 3, "provider": provider}
    first = service.auto_progress_canonical_batch(db_session, **kwargs)
    second = service.auto_progress_canonical_batch(db_session, **kwargs)
    assert (
        first["status"] == second["status"] == "PARTIAL"
        and first["progressed"] == second["progressed"] == 1
        and first["failed"] == second["failed"] == 0
        and first["partial"] == second["partial"] == 1
        and provider.calls == 1
    )
    assert len(db_session.execute(select(HistoricalSignal)).scalars().all()) == 1 and len(db_session.execute(select(HistoricalReplayRun)).scalars().all()) == 1


def test_multiple_targets_are_preserved_and_partial_target_does_not_close_lifecycle(db_session):
    batch, _, _, projection = _auto_batch(db_session, raw_text="#BTCUSDT LONG Entry 100 Stop 90 TP1 105@50% TP2 110@50% Futures", ai_record=_ai_record(targets=(("105", "50"), ("110", "50"))))
    assert projection["status"] == "SUCCESS"
    result = HistoricalForwardingService().auto_progress_canonical_batch(
        db_session,
        batch_id=batch.id,
        replay_end=SOURCE_TIME + timedelta(minutes=10),
        limit=3,
        provider=FakeProvider(_candles(high=106)),
    )
    assert result["progressed"] == 1
    signal = db_session.execute(select(HistoricalSignal)).scalar_one()
    assert len(signal.targets) == 2 and result["items"][0]["lifecycle_status"] == "ACTIVE_POSITION"


def test_ambiguous_candle_is_unverifiable_and_not_final(db_session):
    batch, _, _, _ = _auto_batch(db_session, raw_text="#BTCUSDT LONG Entry 100 Stop 90 TP1 110 Futures", ai_record=_ai_record())
    result = HistoricalForwardingService().auto_progress_canonical_batch(
        db_session,
        batch_id=batch.id,
        replay_end=SOURCE_TIME + timedelta(minutes=10),
        limit=3,
        provider=FakeProvider(_candles(high=110, low=90)),
    )
    item = result["items"][0]
    assert item["replay_status"] == "COMPLETED_UNVERIFIABLE" and item["lifecycle_status"] == "CLOSED_UNVERIFIABLE" and item["status"] == "REPLAYED" and result["status"] == "COMPLETED_UNVERIFIABLE"


def test_completed_unverifiable_is_not_partial_or_failed(db_session):
    batch, _, _, _ = _auto_batch(
        db_session,
        raw_text="#BTCUSDT LONG Entry 100 Stop 90 TP1 110 Futures", ai_record=_ai_record(),
    )

    result = HistoricalForwardingService().auto_progress_canonical_batch(
        db_session,
        batch_id=batch.id,
        replay_end=SOURCE_TIME + timedelta(minutes=10),
        limit=3,
        provider=FakeProvider(
            _candles(high=110, low=90),
        ),
    )

    assert result["progressed"] == 1
    assert result["failed"] == 0
    assert result["partial"] == 0
    assert result["review_required"] == 0
    assert result["status"] == "COMPLETED_UNVERIFIABLE"

    item = result["items"][0]

    assert item["replay_status"] == "COMPLETED_UNVERIFIABLE"
    assert item["status"] == "REPLAYED"


def test_replay_partial_is_partial_not_failed(db_session):
    batch, _, _, _ = _auto_batch(
        db_session,
        raw_text="#BTCUSDT LONG Entry 100 Stop 90 TP1 110 Futures", ai_record=_ai_record(),
    )

    provider = FakeProvider(
        [
            MarketCandle(
                asset="BTCUSDT",
                market="Futures",
                open_time=SOURCE_TIME,
                open=100,
                high=101,
                low=99,
                close=100,
                volume=1,
                data_source="FAKE",
            )
        ]
    )

    result = HistoricalForwardingService().auto_progress_canonical_batch(
        db_session,
        batch_id=batch.id,
        replay_end=SOURCE_TIME + timedelta(days=9),
        limit=1,
        provider=provider,
    )

    assert result["progressed"] == 1
    assert result["failed"] == 0
    assert result["partial"] == 1
    assert result["review_required"] == 0
    assert result["status"] == "PARTIAL"

    item = result["items"][0]

    assert item["status"] == "REPLAY_PARTIAL"
    assert item["replay_status"] == "REPLAY_PARTIAL"


def test_replay_window_shortfall_is_explicit_and_reaches_canonical_g6(db_session):
    old_time = datetime(2025, 1, 1, 12, 0, tzinfo=timezone.utc)
    batch, _, _, _ = _auto_batch(
        db_session,
        raw_text="#BTCUSDT LONG Entry 100 Stop 90 TP1 110 Futures", ai_record=_ai_record(),
        source_time=old_time,
    )
    provider = FakeProvider([
        MarketCandle(asset="BTCUSDT", market="Futures", open_time=old_time, open=100, high=101, low=99, close=100, volume=1, data_source="FAKE"),
        MarketCandle(asset="BTCUSDT", market="Futures", open_time=old_time + timedelta(minutes=15), open=100, high=101, low=99, close=100, volume=1, data_source="FAKE"),
    ])
    result = HistoricalForwardingService().auto_progress_canonical_batch(
        db_session,
        batch_id=batch.id,
        replay_end=old_time + timedelta(days=9),
        limit=2,
        provider=provider,
    )
    item = result["items"][0]
    assert result["progressed"] == 1
    assert result["failed"] == 0
    assert result["partial"] == 1
    assert result["status"] == "PARTIAL"
    assert item["status"] == "REPLAY_PARTIAL"
    assert item["coverage_status"] == "PARTIAL_WINDOW"
    assert item["replay_status"] == "REPLAY_PARTIAL"
    assert provider.calls == 1
    runs = db_session.execute(select(HistoricalReplayRun)).scalars().all()
    assert len(runs) == 1 and runs[0].status == "REPLAY_PARTIAL" and runs[0].coverage_status == "PARTIAL_WINDOW" and len(db_session.execute(select(HistoricalSignal)).scalars().all()) == 1


def test_mixed_batch_progresses_eligible_item_and_keeps_incomplete_item_staged(db_session, caplog):
    batch, _, _, _ = _auto_batch(db_session, raw_text="#BTCUSDT LONG Entry 100 Stop 90 TP1 110 Futures", ai_record=_ai_record())
    second = HistoricalForwardReceipt(
        batch_id=batch.id,
        forwarding_user_id=77,
        receiver_chat_id=700,
        receiver_message_id=7002,
        source_chat_id=-1007001,
        source_message_id=7002,
        source_message_revision=0,
        source_origin_type="CHANNEL",
        source_message_timestamp=SOURCE_TIME + timedelta(minutes=5),
        raw_text="#ETHUSDT LONG Entry 200 Futures",
        content_hash="c" * 64,
        validation_status="STAGED",
        metadata_json={"event_kind": "INITIAL_SIGNAL"},
    )
    db_session.add(second)
    db_session.flush()
    revision = HistoricalMessageFoundationService().record_receipt(db_session, receipt=second)
    projection = HistoricalSemanticMaterializationService().materialize_revision(db_session, revision_id=revision.id)
    batch.total_records = 2
    batch.accepted_records = 2
    db_session.flush()
    assert projection["status"] == "INCOMPLETE"
    result = HistoricalForwardingService().auto_progress_canonical_batch(
        db_session,
        batch_id=batch.id,
        replay_end=SOURCE_TIME + timedelta(minutes=10),
        limit=3,
        provider=FakeProvider(_candles(high=111)),
    )
    assert result["progressed"] == 1 and result["review_required"] == 1 and batch.status == "STAGING" and second.validation_status == "STAGED" and len(db_session.execute(select(HistoricalSignal)).scalars().all()) == 1
    assert result["items"][1]["status"] == "REVIEW_REQUIRED" and result["items"][1]["reason"] == "AUTO_PROGRESS_BLOCKED:SEMANTIC_REVIEW_REQUIRED"
    gate_logs = [r.getMessage() for r in caplog.records if "Semantic gate blocked" in r.getMessage()]
    assert len(gate_logs) == 1 and "status=INCOMPLETE" in gate_logs[0] and "stop_loss" in gate_logs[0]
    assert "ETHUSDT" not in gate_logs[0] and "200" not in gate_logs[0].split("missing=")[0].split("receipt_id=")[0]  # names only, no message content
    assert db_session.execute(select(Recommendation)).scalars().all() == [] and db_session.execute(select(UserTrade)).scalars().all() == [] and db_session.execute(select(PublicationDelivery)).scalars().all() == []


def test_auto_policy_never_sets_human_reviewer_identity(db_session):
    batch, _, revision, _ = _auto_batch(db_session, raw_text="#BTCUSDT LONG Entry 100 Stop 90 TP1 110 Futures", ai_record=_ai_record())
    result = HistoricalForwardingService().auto_progress_canonical_batch(
        db_session,
        batch_id=batch.id,
        replay_end=SOURCE_TIME + timedelta(minutes=10),
        limit=3,
        provider=FakeProvider(_candles(high=111)),
    )
    draft = db_session.execute(
        select(HistoricalRecommendationDraft).where(HistoricalRecommendationDraft.revision_id == revision.id)
    ).scalar_one()
    assert result["status"] == "COMPLETED" and draft.reviewed_by_user_id is None and draft.override_json["actor_type"] == "SYSTEM_POLICY" and draft.override_json["human_reviewer"] is False and draft.override_json["live_activation"] is False


def test_same_source_message_id_is_duplicate_and_rehydrates_final_replay(db_session):
    batch, _, _, _ = _auto_batch(db_session, raw_text="#BTCUSDT LONG Entry 100 Stop 90 TP1 110 Futures", ai_record=_ai_record())
    first = HistoricalForwardingService().auto_progress_canonical_batch(
        db_session,
        batch_id=batch.id,
        replay_end=SOURCE_TIME + timedelta(minutes=10),
        limit=3,
        provider=FakeProvider(_candles(high=111)),
    )
    assert first["status"] == "COMPLETED"

    duplicate_batch = HistoricalForwardingService().start_batch(
        db_session,
        channel_catalog_id=batch.channel_catalog_id,
        requested_by_user_id=77,
        expected_source_chat_id=-1007001,
        mode="SINGLE",
        max_records=1,
    )
    duplicate = HistoricalForwardingService().stage_message(
        db_session,
        batch_id=duplicate_batch.id,
        message=ForwardedMessageInput(
            receiver_chat_id=701,
            receiver_message_id=8001,
            forwarding_user_id=77,
            source_chat_id=-1007001,
            source_message_id=7001,
            source_origin_type="CHANNEL",
            source_message_timestamp=SOURCE_TIME,
            raw_text="#BTCUSDT LONG Entry 100 Stop 90 TP1 110 Futures",
            metadata={"source_title": "Canonical historical source"},
        ),
    )
    assert duplicate.validation_status == "DUPLICATE"
    resolution = duplicate.metadata_json["duplicate_resolution"]
    assert resolution["status"] == "ALREADY_REGISTERED"
    assert resolution["replay"]["replay_status"] == "COMPLETED"
    assert resolution["replay"]["lifecycle_status"] == "CLOSED_TARGETS"

    preview = HistoricalForwardingService().preview_batch(db_session, batch_id=duplicate_batch.id)
    assert preview.accepted_records == 0
    assert preview.duplicate_records == 1
    assert preview.manifest["records"][0]["metadata"]["validation_status"] == "DUPLICATE"

    result = HistoricalForwardingService().auto_progress_canonical_batch(
        db_session,
        batch_id=duplicate_batch.id,
        replay_end=SOURCE_TIME + timedelta(minutes=10),
        limit=3,
        provider=FakeProvider(_candles(high=111)),
    )
    assert result["status"] == "ALREADY_REGISTERED"
    assert result["progressed"] == 0
    assert result["failed"] == 0
    assert result["partial"] == 0
    assert result["duplicate_count"] == 1
    assert result["items"][0]["status"] == "ALREADY_REGISTERED"
    assert result["items"][0]["replay_status"] == "COMPLETED"


def test_same_content_with_different_source_message_id_is_new_recommendation(db_session):
    batch, _, _, _ = _auto_batch(db_session, raw_text="#BTCUSDT LONG Entry 100 Stop 90 TP1 110 Futures", ai_record=_ai_record())
    service = HistoricalForwardingService()
    new_batch = service.start_batch(
        db_session,
        channel_catalog_id=batch.channel_catalog_id,
        requested_by_user_id=77,
        expected_source_chat_id=-1007001,
        mode="SINGLE",
        max_records=1,
    )
    receipt = service.stage_message(
        db_session,
        batch_id=new_batch.id,
        message=ForwardedMessageInput(
            receiver_chat_id=701,
            receiver_message_id=8002,
            forwarding_user_id=77,
            source_chat_id=-1007001,
            source_message_id=7002,
            source_origin_type="CHANNEL",
            source_message_timestamp=SOURCE_TIME,
            raw_text="#BTCUSDT LONG Entry 100 Stop 90 TP1 110 Futures",
            metadata={"source_title": "Canonical historical source"},
        ),
    )
    assert receipt.validation_status == "STAGED"
    preview = service.preview_batch(db_session, batch_id=new_batch.id)
    assert preview.accepted_records == 1
    assert preview.duplicate_records == 0
    assert preview.manifest["records"][0]["telegram_message_id"] == 7002


def test_same_visible_reference_from_different_source_channel_is_independent(db_session):
    first_batch, first_receipt, _, _ = _auto_batch(
        db_session,
        raw_text="REC-EXAMPLE BTCUSDT LONG Entry 100 Stop 90 TP1 110 Futures",
        source_chat_id=-1007001,
    )
    second_catalog = ChannelCatalog(
        telegram_channel_id=-1007002,
        channel_code="INDEPENDENT-SOURCE",
        public_ref="INDEPENDENT-SOURCE",
        title="Independent source channel",
        is_active=True,
    )
    db_session.add(second_catalog)
    db_session.flush()
    service = HistoricalForwardingService()
    second_batch = service.start_batch(
        db_session,
        channel_catalog_id=second_catalog.id,
        requested_by_user_id=77,
        expected_source_chat_id=-1007002,
        mode="SINGLE",
        max_records=1,
    )
    second_receipt = service.stage_message(
        db_session,
        batch_id=second_batch.id,
        message=ForwardedMessageInput(
            receiver_chat_id=701,
            receiver_message_id=8003,
            forwarding_user_id=77,
            source_chat_id=-1007002,
            source_message_id=7001,
            source_origin_type="CHANNEL",
            source_message_timestamp=SOURCE_TIME,
            raw_text="REC-EXAMPLE BTCUSDT LONG Entry 100 Stop 90 TP1 110 Futures",
            metadata={"source_title": "Independent source channel"},
        ),
    )
    assert first_batch.id != second_batch.id
    assert first_receipt.validation_status == "STAGED"
    assert second_receipt.validation_status == "STAGED"
    assert first_receipt.source_chat_id != second_receipt.source_chat_id


def test_duplicate_partial_is_classified_as_partial_not_failed(db_session, caplog):
    caplog.set_level(logging.INFO)
    batch, _, _, _ = _auto_batch(
        db_session,
        raw_text="#BTCUSDT LONG Entry 100 Stop 90 TP1 110 Futures", ai_record=_ai_record(),
    )

    first = HistoricalForwardingService().auto_progress_canonical_batch(
        db_session,
        batch_id=batch.id,
        replay_end=SOURCE_TIME + timedelta(days=9),
        limit=1,
        provider=FakeProvider(
            [
                MarketCandle(
                    asset="BTCUSDT",
                    market="Futures",
                    open_time=SOURCE_TIME,
                    open=100,
                    high=101,
                    low=99,
                    close=100,
                    volume=1,
                    data_source="FAKE",
                )
            ]
        ),
    )

    assert first["progressed"] == 1
    assert first["failed"] == 0
    assert first["partial"] == 1
    assert first["status"] == "PARTIAL"

    duplicate_batch = HistoricalForwardingService().start_batch(
        db_session,
        channel_catalog_id=batch.channel_catalog_id,
        requested_by_user_id=77,
        expected_source_chat_id=-1007001,
        mode="SINGLE",
        max_records=1,
    )

    duplicate = HistoricalForwardingService().stage_message(
        db_session,
        batch_id=duplicate_batch.id,
        message=ForwardedMessageInput(
            receiver_chat_id=701,
            receiver_message_id=8001,
            forwarding_user_id=77,
            source_chat_id=-1007001,
            source_message_id=7001,
            source_origin_type="CHANNEL",
            source_message_timestamp=SOURCE_TIME,
            raw_text="#BTCUSDT LONG Entry 100 Stop 90 TP1 110 Futures",
            metadata={"source_title": "Canonical historical source"},
        ),
    )

    assert duplicate.validation_status == "DUPLICATE"

    result = HistoricalForwardingService().auto_progress_canonical_batch(
        db_session,
        batch_id=duplicate_batch.id,
        replay_end=SOURCE_TIME + timedelta(days=9),
        limit=1,
        provider=FakeProvider(
            [
                MarketCandle(
                    asset="BTCUSDT",
                    market="Futures",
                    open_time=SOURCE_TIME,
                    open=100,
                    high=101,
                    low=99,
                    close=100,
                    volume=1,
                    data_source="FAKE",
                )
            ]
        ),
    )

    assert result["progressed"] == 0

    assert result["failed"] == 0
    assert result["partial"] == 1
    assert result["duplicate_count"] == 1
    assert result["status"] == "PARTIAL"

    item = result["items"][0]

    assert item["status"] == "ALREADY_REGISTERED"
    assert item["replay_status"] == "REPLAY_PARTIAL"
    assert "Historical forwarding decision" in caplog.text
    assert f"receipt_id={duplicate.id}" in caplog.text
    assert "source_chat_id=-1007001" in caplog.text
    assert "decision=REUSE_OR_REPROCESS" in caplog.text
    assert "replay_status=REPLAY_PARTIAL" in caplog.text


def test_admitted_claim_compares_only_to_its_same_study_owner_reviewed_original(db_session):
    from capitalguard.application.services.historical_claim_comparison import compare_claim_to_reviewed_original
    from capitalguard.infrastructure.db.repository import UserRepository

    owner = UserRepository(db_session).find_or_create(telegram_id=930401, first_name="Claim review fixture")
    batch, original, original_revision, projection = _auto_batch(
        db_session, raw_text="#BTCUSDT LONG Entry 100 Stop 90 TP1 110 Futures", ai_record=_ai_record(),
    )
    batch.requested_by_user_id = original.forwarding_user_id = owner.id
    claim = HistoricalForwardReceipt(
        batch_id=batch.id, forwarding_user_id=owner.id, receiver_chat_id=700, receiver_message_id=7002,
        source_chat_id=original.source_chat_id, source_message_id=7002, source_message_revision=0,
        source_origin_type="CHANNEL", source_message_timestamp=SOURCE_TIME + timedelta(minutes=20),
        raw_text="TP1 hit", content_hash=HistoricalForwardingService._source_content_hash("TP1 hit", {}),
        validation_status="STAGED", metadata_json={},
    )
    db_session.add(claim)
    db_session.flush()
    foundation = HistoricalMessageFoundationService()
    claim_revision = foundation.record_receipt(db_session, receipt=claim)
    args = dict(receipt=claim, owner_id=owner.id, source_chat_id=original.source_chat_id)
    assert compare_claim_to_reviewed_original(db_session, **args) == {"status": "ORIGINAL_NOT_VERIFIED"}
    relation = foundation.propose_relationship(
        db_session, source_message_id=claim_revision.message_id, target_message_id=original_revision.message_id,
        relationship_type="CLAIMS_RESULT_FOR", confidence=1, evidence={"method": "fixture reviewed evidence"},
    )
    assert compare_claim_to_reviewed_original(db_session, **args) == {"status": "ORIGINAL_NOT_VERIFIED"}
    foundation.review_relationship(db_session, relationship_id=relation.id, reviewer_user_id=owner.id, status="ACCEPTED")
    assert compare_claim_to_reviewed_original(db_session, **args) == {"status": "ORIGINAL_COMPARISON_UNAVAILABLE"}
    # Force the first hit to a later closed candle, not amid the possible entry bar.
    service = HistoricalForwardingService()
    bars = [MarketCandle(asset="BTCUSDT", market="Futures", open_time=SOURCE_TIME + timedelta(minutes=i),
                         open=100, high=111 if i >= 5 else 101, low=99, close=100, volume=1, data_source="FAKE")
            for i in range(11)]
    scan = service.auto_progress_canonical_batch(db_session, batch_id=batch.id, replay_end=SOURCE_TIME + timedelta(minutes=10),
                                                limit=11, provider=FakeProvider(bars))
    assert projection["status"] == "SUCCESS" and scan["progressed"] == 1
    result = next(x for x in scan["items"] if x["receipt_id"] == claim.id)
    run = db_session.scalar(select(HistoricalReplayRun))
    assert (run.status, run.coverage_status, run.ambiguity_status) == ("COMPLETED", "FULL", "NONE"), run.result_json
    assert result["claim_comparison"] == {"status": "ORIGINAL_CONFIRMS_TARGET"}, (run.interval, run.dataset_hash, run.result_json)
    assert len(db_session.scalars(select(HistoricalSignal)).all()) == 1 and claim.evidence_id is None
    assert compare_claim_to_reviewed_original(db_session, **{**args, "owner_id": owner.id + 1}) is None
    assert not any("claim_comparison" in x for x in batch.metadata_json["auto_progression"]["items"])
    claim.raw_text = "Trade closed.\nNet result: +11%"
    db_session.flush()
    assert compare_claim_to_reviewed_original(db_session, **args) == {"status": "ORIGINAL_COMPARISON_UNAVAILABLE"}


def test_c_batch_summary_through_the_real_finalizer_counts_a_duplicate_once(db_session):
    """The C batch contract consumes the real finalizer's items: a duplicate receipt enters the
    duplicate bucket exactly once, and the canonical batch's replayed item is measured."""
    from capitalguard.application.services.summary_contract import summarize_batch

    batch, _, _, _ = _auto_batch(db_session, raw_text="#BTCUSDT LONG Entry 100 Stop 90 TP1 110 Futures", ai_record=_ai_record())
    first = HistoricalForwardingService().auto_progress_canonical_batch(
        db_session, batch_id=batch.id, replay_end=SOURCE_TIME + timedelta(minutes=10),
        limit=3, provider=FakeProvider(_candles(high=111)))
    assert first["status"] == "COMPLETED"

    duplicate_batch = HistoricalForwardingService().start_batch(
        db_session, channel_catalog_id=batch.channel_catalog_id, requested_by_user_id=77,
        expected_source_chat_id=-1007001, mode="SINGLE", max_records=1)
    duplicate = HistoricalForwardingService().stage_message(
        db_session,
        batch_id=duplicate_batch.id,
        message=ForwardedMessageInput(
            receiver_chat_id=701, receiver_message_id=8001, forwarding_user_id=77,
            source_chat_id=-1007001, source_message_id=7001, source_origin_type="CHANNEL",
            source_message_timestamp=SOURCE_TIME,
            raw_text="#BTCUSDT LONG Entry 100 Stop 90 TP1 110 Futures",
            metadata={"source_title": "Canonical historical source"}),
    )
    assert duplicate.validation_status == "DUPLICATE"
    result = HistoricalForwardingService().auto_progress_canonical_batch(
        db_session, batch_id=duplicate_batch.id, replay_end=SOURCE_TIME + timedelta(minutes=10),
        limit=3, provider=FakeProvider(_candles(high=111)))
    assert result["items"][0]["status"] == "ALREADY_REGISTERED"

    dup_contract = summarize_batch(db_session, duplicate_batch.id, items=result["items"])
    b = dup_contract["inputs"]["breakdown"]
    assert b["duplicate"] == 1
    assert dup_contract["inputs"]["received"] == 1
    assert dup_contract["inputs"]["accounted"] == 1  # one receipt, exactly one bucket
    assert dup_contract["inputs"]["reconciled"] is True
    assert dup_contract["outcome"]["measurable"]["count"] == 0

    canonical = summarize_batch(db_session, batch.id, items=first["items"])
    cb = canonical["inputs"]["breakdown"]
    assert cb["closed_targets"] == 1
    # Single target with no stated share: the whole position closes there, so it
    # measures legitimately (unknown is null now, never a stored zero).
    assert canonical["outcome"]["not_measurable"] == {}
    assert canonical["outcome"]["measurable"]["count"] == 1
    assert canonical["inputs"]["received"] == 1 and canonical["inputs"]["reconciled"] is True

    # The real card render over the real finalizer's contract: the duplicate batch's ledger
    # shows the duplicate bucket once and the displayed buckets sum to the displayed received.
    from capitalguard.interfaces.telegram.presentation_adapter import build_batch_summary
    view = build_batch_summary({"total_records": 1}, contract=dup_contract)
    assert "مكررة (سبق تسجيلها) 1" in view.text
    shown = {k: v for k, v in dup_contract["inputs"]["breakdown"].items() if v}
    assert sum(shown.values()) == dup_contract["inputs"]["received"]


@pytest.mark.anyio
async def test_c_batch_card_via_real_telegram_finalizer_dispatch(db_session, monkeypatch):
    """The C ledger reaches the user through the real Telegram finalizer: the actual
    _finalize_auto_batch_job dispatch, its real progression call, real summarize_batch wiring
    and the real card render - not a direct service/renderer invocation."""
    from contextlib import contextmanager
    from types import SimpleNamespace as NS

    from capitalguard.application.services.historical_signal_service import HistoricalSignalService
    from capitalguard.infrastructure.db.models import ChannelCatalog, HistoricalForwardReceipt
    from capitalguard.interfaces.telegram import historical_forwarding_handler as hfh

    catalog = ChannelCatalog(telegram_channel_id=-1007001, channel_code="AUTO-PROGRESSION",
                             public_ref="AUTO-PROGRESSION", title="Canonical historical source", is_active=True)
    db_session.add(catalog)
    db_session.flush()
    batch = HistoricalSignalService().create_import_batch(
        db_session, source_kind="TELEGRAM_FORWARD",
        manifest=[{"message_id": 7001}, {"message_id": 7002}],
        channel_catalog_id=catalog.id,
        metadata={"mode": "AUTO", "source_chat_id": catalog.telegram_channel_id,
                  "claim_status": "CANONICAL", "canonical_channel_catalog_id": catalog.id,
                  "discovery_source": "DIRECT_FORWARD"})
    batch.status = "STAGING"
    batch.requested_by_user_id = 77
    batch.total_records = 2
    batch.accepted_records = 2
    for mid, text, record in (
            (7001, "#BTCUSDT LONG Entry 100 Stop 90 TP1 110 Futures", _ai_record()),
            (7002, "#ETHUSDT LONG Entry 200 Stop 190 TP1 220 Futures",
             _ai_record(asset="ETHUSDT", entry="200", stop="190", targets=(("220", None),)))):
        receipt = HistoricalForwardReceipt(
            batch_id=batch.id, forwarding_user_id=77, receiver_chat_id=700, receiver_message_id=mid,
            source_chat_id=catalog.telegram_channel_id, source_message_id=mid, source_message_revision=0,
            source_origin_type="CHANNEL", source_message_timestamp=SOURCE_TIME, raw_text=text,
            content_hash=HistoricalForwardingService._source_content_hash(text, {}),
            validation_status="STAGED",
            metadata_json={"event_kind": "INITIAL_SIGNAL", "intake_mode": "DIRECT_AUTO",
                           "ai_routing": record})
        db_session.add(receipt)
        db_session.flush()
        revision = HistoricalMessageFoundationService().record_receipt(db_session, receipt=receipt)
        HistoricalSemanticMaterializationService().materialize_revision(db_session, revision_id=revision.id)
        db_session.flush()

    # The finalizer runs the progression itself; only its market-data provider is substituted
    # (the sandbox has no network), exactly the seam production injects a real provider through.
    monkeypatch.setattr(
        "capitalguard.infrastructure.market.historical_ohlcv_provider.BinanceHistoricalOhlcvProvider",
        lambda **kw: FakeProvider(_candles(high=111)))

    @contextmanager
    def scope():
        yield db_session

    monkeypatch.setattr(hfh, "session_scope", scope)

    sent = []

    class _Bot:
        async def send_message(self, chat_id, text, **kw):
            sent.append(text)
            return NS(message_id=1)

    context = NS(job=NS(data={"batch_id": batch.id, "chat_id": 555001}), bot=_Bot(), bot_data={}, user_data={})
    await hfh._finalize_auto_batch_job(context)
    text = "\n".join(sent)
    assert "أُغلقت بالأهداف" in text  # the real card carries the real contract's ledger
    assert "SHARES" not in text  # internal reason codes never leak to the user card
