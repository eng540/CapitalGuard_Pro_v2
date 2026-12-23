from datetime import timedelta

from sqlalchemy import delete

from capitalguard.application.services.closed_result import classify_closed_result
from capitalguard.application.services.historical_ai_routing_record import raw_text_sha256
from capitalguard.application.services.historical_forwarding_service import HistoricalForwardingService
from capitalguard.application.services.historical_message_foundation_service import HistoricalMessageFoundationService
from capitalguard.application.services.historical_semantic_materialization_service import HistoricalSemanticMaterializationService
from capitalguard.application.services.historical_signal_service import HistoricalSignalService
from capitalguard.infrastructure.db.models import ChannelCatalog, HistoricalForwardReceipt, HistoricalReplayRun
from capitalguard.interfaces.telegram.presentation_adapter import build_batch_summary, build_single_result_card

from tests.test_historical_forwarding_auto_progression import SOURCE_TIME, FakeProvider, _candles

CLOSED = "#BTCUSDT LONG\nEntry 88,246\nTP1: 89,000\nTP2: 90,000\nSL: 87,000\nTRADE CLOSED\nResult: +1.76%\nExit price: 90,000\nLatest Updates: Final Close"


def test_closed_result_is_labeled_with_stated_result():
    got = classify_closed_result(CLOSED)
    assert got == {"stated_result_pct": "+1.76", "exit_price": "90000"}


def test_new_signals_and_conditional_close_are_not_closed_results():
    assert classify_closed_result("#BTCUSDT LONG Entry 100 Stop 90 TP1 110") is None
    assert classify_closed_result("LONG entry 100, stop on a daily close below 90, TP 110") is None
    assert classify_closed_result("Trade closed") is None  # marker alone, no result or exit price
    assert classify_closed_result(None) is None


def _ai_batch(db_session, raw_text="#BTCUSDT LONG Entry 100 Stop 90 TP1 110 Futures", target="110"):
    """Canonical batch whose receipt carries the AI reading (2026-12-22 19:52:
    AI alone reads; no local interpreter fills values from raw text, so a
    receipt without a reading is INCOMPLETE and never simulates)."""
    catalog = ChannelCatalog(telegram_channel_id=-1007001, channel_code="AUTO-PROGRESSION",
                             public_ref="AUTO-PROGRESSION", title="Canonical historical source", is_active=True)
    db_session.add(catalog); db_session.flush()
    batch = HistoricalSignalService().create_import_batch(
        db_session, source_kind="TELEGRAM_FORWARD", manifest=[{"message_id": 7001}],
        channel_catalog_id=catalog.id,
        metadata={"mode": "AUTO", "source_chat_id": catalog.telegram_channel_id,
                  "claim_status": "CANONICAL", "canonical_channel_catalog_id": catalog.id,
                  "discovery_source": "DIRECT_FORWARD"})
    batch.status = "STAGING"; batch.requested_by_user_id = 77
    batch.total_records = 1; batch.accepted_records = 1
    reading = {"asset": "BTCUSDT", "side": "LONG", "market": "FUTURES", "entry": "100",
               "stop_loss": "90", "targets": [{"price": target, "close_percent": None, "pct_observed": False}]}
    record = {"mode": "AI_FIRST", "outcome": "AI_PARSED", "final_reading": reading,
              "raw_text_sha256": raw_text_sha256(raw_text),
              "contract": {"fields": {k: {"status": "EXTRACTED", "value": reading.get(k)}
                                      for k in ("side", "asset", "entry", "stop_loss")},
                           "missing": [], "conflicting": []},
              "gate": {"applied": False, "unverified": []}}
    receipt = HistoricalForwardReceipt(
        batch_id=batch.id, forwarding_user_id=77, receiver_chat_id=700, receiver_message_id=7001,
        source_chat_id=catalog.telegram_channel_id, source_message_id=7001, source_message_revision=0,
        source_origin_type="CHANNEL", source_message_timestamp=SOURCE_TIME, raw_text=raw_text,
        content_hash=HistoricalForwardingService._source_content_hash(raw_text, {}),
        validation_status="STAGED",
        metadata_json={"event_kind": "INITIAL_SIGNAL", "ai_routing": record, "decision_reading": reading})
    db_session.add(receipt); db_session.flush()
    revision = HistoricalMessageFoundationService().record_receipt(db_session, receipt=receipt)
    projection = HistoricalSemanticMaterializationService().materialize_revision(db_session, revision_id=revision.id)
    db_session.flush()
    return batch, receipt, revision, projection


def _pass(db_session, batch):
    return HistoricalForwardingService().auto_progress_canonical_batch(
        db_session, batch_id=batch.id, replay_end=SOURCE_TIME + timedelta(minutes=10), limit=3, provider=FakeProvider(_candles(high=111)))


def test_second_pass_after_lost_summary_reports_the_stored_replay_not_zero(db_session):
    batch, receipt, _, _ = _ai_batch(db_session, raw_text="#BTCUSDT LONG Entry 100 Stop 90 TP1 110 Futures")
    first = _pass(db_session, batch)
    assert first["items"][0]["replay_status"] == "COMPLETED"
    meta = dict(batch.metadata_json); meta.pop("auto_progression"); batch.metadata_json = meta  # the first pass's summary was lost
    db_session.flush()
    second = _pass(db_session, batch)
    assert len(second["items"]) == 1
    item = second["items"][0]
    assert item["replay_status"] == "COMPLETED" and item["recovered_from_db"] is True and item["lifecycle_status"] == "CLOSED_TARGETS"


def test_ingested_receipt_without_replay_run_is_pending_with_reason_not_invisible(db_session):
    batch, receipt, _, _ = _ai_batch(db_session, raw_text="#BTCUSDT LONG Entry 100 Stop 90 TP1 110 Futures")
    _pass(db_session, batch)
    db_session.execute(delete(HistoricalReplayRun)); db_session.flush()
    meta = dict(batch.metadata_json); meta.pop("auto_progression"); batch.metadata_json = meta
    db_session.flush()
    second = _pass(db_session, batch)
    item = second["items"][0]
    assert item["status"] == "REPLAY_NOT_RUN" and item["reason"] == "NO_REPLAY_RUN_RECORDED"


def test_single_card_shows_closed_label_stated_result_and_start_caveat():
    card = build_single_result_card({"asset": "BTCUSDT", "side": "LONG", "entry": "88246", "stop_loss": "87000", "targets": ["89000"]},
                                    closed_result={"stated_result_pct": "1.76", "exit_price": "90000"},
                                    value_warnings=("هدف في عكس اتجاه الصفقة بالنسبة للدخول",))
    assert "تبدو هذه الرسالة نتيجة صفقة مغلقة" in card.text and "1.76%" in card.text and "وقت الإشارة الأصلي غير معروف" in card.text
    assert "هدف في عكس اتجاه الصفقة" in card.text
    assert "رفض" not in card.text.replace("لا تُرفض", "")


def test_batch_summary_counts_closed_results_and_never_calls_them_rejected():
    view = build_batch_summary({"total_records": 5, "processed_records": 5, "complete_records": 5, "incomplete_records": 0,
                                "closed_result_records": 5, "replay_status": "PARTIAL"},
                               extracted_items=[{"asset": "BTCUSDT", "side": "LONG", "entry": "1", "stop_loss": "0.5", "targets": [2],
                                                 "_closed_result": {"stated_result_pct": "1"}, "_value_warnings": ["تحذير قيمة"]}])
    # Stage 6: the summary is a count header; the value warning lives on the
    # per-recommendation card that follows it, not in the summary.
    assert "تبدو نتائج صفقات مغلقة منشورة: 5" in view.text and "بطاقة لكل توصية تلي هذا الملخص" in view.text
    card = build_single_result_card({"asset": "BTCUSDT", "side": "LONG", "entry": "1", "stop_loss": "0.5", "targets": ["2"]},
                                    closed_result={"stated_result_pct": "1"}, value_warnings=("تحذير قيمة",))
    assert "تحذير قيمة" in card.text


def test_open_signal_with_exit_price_wording_is_not_labeled():
    assert classify_closed_result("#BTCUSDT LONG Entry 100 Stop 90 TP1 110 (exit price target 110)") is None
    assert classify_closed_result("Exit price: 110 planned. Entry 100, SL 90") is None


def test_finalize_path_reads_label_and_warnings_from_the_real_manifest_record(db_session):
    from capitalguard.application.services.frictionless_ingestion_service import FrictionlessIngestionService
    from capitalguard.interfaces.telegram.historical_forwarding_handler import closed_label_and_warnings
    text = "#BTCUSDT LONG Entry 100 Stop 90 TP1 95 Futures\nTRADE CLOSED\nResult: +1.76%\nExit price: 95"
    batch, receipt, revision, projection = _ai_batch(db_session, raw_text=text, target="95")
    md = dict(receipt.metadata_json or {}); md["semantic_projection"] = projection; receipt.metadata_json = md
    db_session.flush()
    preview = FrictionlessIngestionService().preview(db_session, batch_id=batch.id)
    record = preview.manifest["records"][0]
    assert "raw_text" in record and "semantic_projection" in (record.get("metadata") or {})
    closed, warnings = closed_label_and_warnings(record, record["metadata"]["semantic_projection"])
    assert closed == {"stated_result_pct": "+1.76", "exit_price": "95"}
    assert any("عكس اتجاه" in w for w in warnings)  # TP1 95 is below a LONG entry of 100


def test_unknown_run_status_is_pending_not_failed_and_missing_materialization_is_not_review(db_session):
    batch, receipt, _, _ = _ai_batch(db_session, raw_text="#BTCUSDT LONG Entry 100 Stop 90 TP1 110 Futures")
    _pass(db_session, batch)
    run = db_session.query(HistoricalReplayRun).one(); run.status = "RUNNING"; db_session.flush()
    item = HistoricalForwardingService._item_from_db(db_session, receipt)
    assert item["replay_status"] == "REPLAY_PENDING" and item["status"] == "REPLAY_PENDING"
    run.status = "FAILED"; db_session.flush()
    assert HistoricalForwardingService._item_from_db(db_session, receipt)["status"] == "REPLAY_FAILED"
    from capitalguard.infrastructure.db.models import HistoricalSignalMaterialization
    db_session.execute(delete(HistoricalReplayRun)); db_session.execute(delete(HistoricalSignalMaterialization)); db_session.flush()
    gone = HistoricalForwardingService._item_from_db(db_session, receipt)
    assert gone["status"] == "NOT_MATERIALIZED" and gone["reason"] == "NO_MATERIALIZATION_RECORD"


def test_a_conditional_stop_is_not_a_close_event_and_a_real_close_is():
    from capitalguard.application.services.frictionless_ingestion_service import FrictionlessIngestionService as F
    # the model decides the relation: a signal carrying a close-conditioned stop is still an initial signal (D25)
    assert F._model_relation({"message_kind": "SIGNAL", "event_kind": "INITIAL"}) == ("INITIAL_SIGNAL", "INITIAL_SIGNAL")
    assert F._model_relation({"event_kind": "CLOSED"}) == ("CLOSE", "CLOSE")
    assert F._model_relation({"message_kind": "CLOSED_REPORT"}) == ("CLOSE", "CLOSE")
