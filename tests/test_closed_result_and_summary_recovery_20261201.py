from datetime import timedelta

from sqlalchemy import delete

from capitalguard.application.services.closed_result import classify_closed_result
from capitalguard.application.services.historical_forwarding_service import HistoricalForwardingService
from capitalguard.infrastructure.db.models import HistoricalReplayRun
from capitalguard.interfaces.telegram.presentation_adapter import build_batch_summary, build_single_result_card

from tests.test_historical_forwarding_auto_progression import SOURCE_TIME, FakeProvider, _auto_batch, _candles

CLOSED = "#BTCUSDT LONG\nEntry 88,246\nTP1: 89,000\nTP2: 90,000\nSL: 87,000\nTRADE CLOSED\nResult: +1.76%\nExit price: 90,000\nLatest Updates: Final Close"


def test_closed_result_is_labeled_with_stated_result():
    got = classify_closed_result(CLOSED)
    assert got == {"stated_result_pct": "+1.76", "exit_price": "90000"}


def test_new_signals_and_conditional_close_are_not_closed_results():
    assert classify_closed_result("#BTCUSDT LONG Entry 100 Stop 90 TP1 110") is None
    assert classify_closed_result("LONG entry 100, stop on a daily close below 90, TP 110") is None
    assert classify_closed_result("Trade closed") is None  # marker alone, no result or exit price
    assert classify_closed_result(None) is None


def _pass(db_session, batch):
    return HistoricalForwardingService().auto_progress_canonical_batch(
        db_session, batch_id=batch.id, replay_end=SOURCE_TIME + timedelta(minutes=10), limit=3, provider=FakeProvider(_candles(high=111)))


def test_second_pass_after_lost_summary_reports_the_stored_replay_not_zero(db_session):
    batch, receipt, _, _ = _auto_batch(db_session, raw_text="#BTCUSDT LONG Entry 100 Stop 90 TP1 110 Futures")
    first = _pass(db_session, batch)
    assert first["items"][0]["replay_status"] == "COMPLETED"
    meta = dict(batch.metadata_json); meta.pop("auto_progression"); batch.metadata_json = meta  # the first pass's summary was lost
    db_session.flush()
    second = _pass(db_session, batch)
    assert len(second["items"]) == 1
    item = second["items"][0]
    assert item["replay_status"] == "COMPLETED" and item["recovered_from_db"] is True and item["lifecycle_status"] == "CLOSED_TARGETS"


def test_ingested_receipt_without_replay_run_is_pending_with_reason_not_invisible(db_session):
    batch, receipt, _, _ = _auto_batch(db_session, raw_text="#BTCUSDT LONG Entry 100 Stop 90 TP1 110 Futures")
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
    assert "نتيجة صفقة مغلقة" in card.text and "1.76%" in card.text and "وقت الإشارة الأصلي غير معروف" in card.text
    assert "هدف في عكس اتجاه الصفقة" in card.text
    assert "رفض" not in card.text.replace("لا تُرفض", "")


def test_batch_summary_counts_closed_results_and_never_calls_them_rejected():
    view = build_batch_summary({"total_records": 5, "processed_records": 5, "complete_records": 5, "incomplete_records": 0,
                                "closed_result_records": 5, "replay_status": "PARTIAL"},
                               extracted_items=[{"asset": "BTCUSDT", "side": "LONG", "entry": "1", "stop_loss": "0.5", "targets": [2],
                                                 "_closed_result": {"stated_result_pct": "1"}, "_value_warnings": ["تحذير قيمة"]}])
    assert "نتائج صفقات مغلقة منشورة: 5" in view.text and "تحذير قيمة" in view.text
