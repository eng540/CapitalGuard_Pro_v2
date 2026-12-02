from sqlalchemy import select
from capitalguard.application.services.historical_content_understanding_service import HistoricalContentUnderstandingService
from capitalguard.application.services.historical_financial_candidate_service import HistoricalFinancialCandidateService
from capitalguard.application.services.historical_message_foundation_service import HistoricalMessageFoundationService
from capitalguard.infrastructure.db.models import HistoricalFinancialCandidate, HistoricalSignal, Recommendation, UserTrade
from tests.test_historical_evidence_ingestion_service import make_reviewed_batch

def test_g3_extracts_provenanced_candidates_without_financial_side_effects(db_session):
    _, receipt = make_reviewed_batch(db_session)
    receipt.raw_text = "#BTCUSDT LONG Entry 62000 SL 60000 TP1 63000 TP2 65000 Leverage 5x Risk 2%"
    receipt.content_hash = "f" * 64
    revision = HistoricalMessageFoundationService().record_receipt(db_session, receipt=receipt)
    interpretation = HistoricalContentUnderstandingService().interpret_revision(db_session, revision_id=revision.id)
    candidates = HistoricalFinancialCandidateService().extract(db_session, interpretation_id=interpretation.id)
    fields = {candidate.field_type for candidate in candidates}
    assert {"ASSET", "DIRECTION", "ENTRY", "STOP_LOSS", "TARGET", "LEVERAGE", "RISK_PERCENT"}.issubset(fields)
    assert all(item.status == "CANDIDATE" and item.review_status == "PENDING" for item in candidates)
    assert all(item.provenance_json["revision_id"] == revision.id and item.span_text for item in candidates)
    assert HistoricalFinancialCandidateService().extract(db_session, interpretation_id=interpretation.id) == candidates
    assert db_session.execute(select(HistoricalSignal)).scalars().all() == []
    assert db_session.execute(select(Recommendation)).scalars().all() == []
    assert db_session.execute(select(UserTrade)).scalars().all() == []


def test_g3_ignores_latest_update_tp_marker_without_price(db_session):
    _, receipt = make_reviewed_batch(db_session)
    receipt.raw_text = "#BTCUSDT LONG Entry 71687.70 Stop 71500 TP1 71700 TP2 71800\nLatest Updates:\n23:05 Tp1"
    receipt.content_hash = "g-latest-update" * 4
    revision = HistoricalMessageFoundationService().record_receipt(db_session, receipt=receipt)
    interpretation = HistoricalContentUnderstandingService().interpret_revision(db_session, revision_id=revision.id)
    candidates = HistoricalFinancialCandidateService().extract(db_session, interpretation_id=interpretation.id)
    targets = [item for item in candidates if item.field_type == "TARGET"]
    assert [item.normalized_value for item in targets] == ["71700", "71800"]
    assert all(item.status == "CANDIDATE" for item in targets)


def test_g3_marks_multiple_entry_candidates_for_review(db_session):
    _, receipt = make_reviewed_batch(db_session)
    receipt.raw_text = "#BTCUSDT LONG Entry 62000 Entry 62500 SL 60000"
    receipt.content_hash = "g" * 64
    revision = HistoricalMessageFoundationService().record_receipt(db_session, receipt=receipt)
    interpretation = HistoricalContentUnderstandingService().interpret_revision(db_session, revision_id=revision.id)
    candidates = HistoricalFinancialCandidateService().extract(db_session, interpretation_id=interpretation.id)
    entries = [item for item in candidates if item.field_type == "ENTRY"]
    assert len(entries) == 2
    assert {(item.status, item.review_status) for item in entries} == {("CONFLICT", "REVIEW_REQUIRED")}


def test_g3_extracts_timeframe_and_condition_as_candidates(db_session):
    _, receipt = make_reviewed_batch(db_session)
    receipt.raw_text = "#BTCUSDT LONG 4h If BTC closes above 62000"
    receipt.content_hash = "h" * 64
    revision = HistoricalMessageFoundationService().record_receipt(db_session, receipt=receipt)
    interpretation = HistoricalContentUnderstandingService().interpret_revision(db_session, revision_id=revision.id)
    candidates = HistoricalFinancialCandidateService().extract(db_session, interpretation_id=interpretation.id)
    assert {item.field_type for item in candidates}.issuperset({"ASSET", "DIRECTION", "TIMEFRAME", "CONDITION"})
    assert all(item.status == "CANDIDATE" for item in candidates)


def test_g3_extracts_percentage_currency_and_strategy_as_candidates(db_session):
    _, receipt = make_reviewed_batch(db_session)
    receipt.raw_text = "#BTCUSDT LONG Risk 2% Strategy: breakout retest USD"
    receipt.content_hash = "i" * 64
    revision = HistoricalMessageFoundationService().record_receipt(db_session, receipt=receipt)
    interpretation = HistoricalContentUnderstandingService().interpret_revision(db_session, revision_id=revision.id)
    candidates = HistoricalFinancialCandidateService().extract(db_session, interpretation_id=interpretation.id)
    assert {item.field_type for item in candidates}.issuperset({"PERCENTAGE", "CURRENCY", "STRATEGY"})
    assert all(item.review_status == "PENDING" for item in candidates)


def test_g3_extracts_entry_zone_as_candidate(db_session):
    _, receipt = make_reviewed_batch(db_session)
    receipt.raw_text = "#BTCUSDT LONG Entry Zone 62000-62500"
    receipt.content_hash = "j" * 64
    revision = HistoricalMessageFoundationService().record_receipt(db_session, receipt=receipt)
    interpretation = HistoricalContentUnderstandingService().interpret_revision(db_session, revision_id=revision.id)
    candidates = HistoricalFinancialCandidateService().extract(db_session, interpretation_id=interpretation.id)
    zone = next(item for item in candidates if item.field_type == "ENTRY_ZONE")
    assert zone.value_json == {"lower": "62000", "upper": "62500"}
    assert zone.status == "CANDIDATE" and zone.review_status == "PENDING"


def test_g3_clock_hour_after_tp_update_marker_is_not_a_target(db_session):
    _, receipt = make_reviewed_batch(db_session)
    receipt.raw_text = (
        "🟢 #BTCUSDT • LONG\n\n🏁 TRADE CLOSED\nResult: 💚 +1.76% | ⏱️ (1d 20h)\nExit: 90,000.00\n────────────────\n"
        "🚪 Entry: 88,246.80\n🛑 Stop : 87,000.00 (Risk: -1.41%)\n\n🎯 TARGETS\n✅ TP1: 89,000.00 (20%)\n✅ TP2: 90,000.00 (80%)\n"
        "────────────────\n🕐 Latest Updates:\n▪️ `11:54` Tp2 ✅\n▪️ `11:54` 💰 Partial Exit\n▪️ `11:54` Final Close\n\n🔍 Open Analytics"
    )
    receipt.content_hash = "h-clock-hour" * 5 + "abcd"
    revision = HistoricalMessageFoundationService().record_receipt(db_session, receipt=receipt)
    interpretation = HistoricalContentUnderstandingService().interpret_revision(db_session, revision_id=revision.id)
    candidates = HistoricalFinancialCandidateService().extract(db_session, interpretation_id=interpretation.id)
    targets = sorted(float(item.normalized_value) for item in candidates if item.field_type == "TARGET")
    assert targets == [89000.0, 90000.0]


def test_g3_clock_hour_directly_after_tp_marker_variants(db_session):
    _, receipt = make_reviewed_batch(db_session)
    receipt.raw_text = "#BTCUSDT LONG Entry 88000 Stop 87000 TP1: 89000 TP2: 90000\n`15:05` Tp3 ✅"
    receipt.content_hash = "i-clock-hour" * 5 + "abcd"
    revision = HistoricalMessageFoundationService().record_receipt(db_session, receipt=receipt)
    interpretation = HistoricalContentUnderstandingService().interpret_revision(db_session, revision_id=revision.id)
    candidates = HistoricalFinancialCandidateService().extract(db_session, interpretation_id=interpretation.id)
    assert sorted(float(i.normalized_value) for i in candidates if i.field_type == "TARGET") == [89000.0, 90000.0]


def test_g3_clock_line_before_real_tp_does_not_shift_index(db_session):
    _, receipt = make_reviewed_batch(db_session)
    receipt.raw_text = "#BTCUSDT LONG Entry 88000 Stop 87000\n`11:54` Tp2 ✅\nTP3: 91000\nTp4: 11:54"
    receipt.content_hash = "j-clock-index" * 4 + "abcdefgh"
    revision = HistoricalMessageFoundationService().record_receipt(db_session, receipt=receipt)
    interpretation = HistoricalContentUnderstandingService().interpret_revision(db_session, revision_id=revision.id)
    candidates = HistoricalFinancialCandidateService().extract(db_session, interpretation_id=interpretation.id)
    rows = [(i.raw_value_json if hasattr(i, "raw_value_json") else i.value_json, i.normalized_value) for i in candidates if i.field_type == "TARGET"]
    assert [v for _, v in rows] == ["91000"]
    assert rows[0][0].get("index") == 1
