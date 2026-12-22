"""A4 (F-62/F-66/F-77): word boundaries in historical label/event matching and consistent corrections only."""
import pytest

from capitalguard.application.services.financial_consistency_service import FinancialConsistencyService
from capitalguard.application.services.historical_adjudication_service import HistoricalAdjudicationService
from capitalguard.application.services.historical_content_understanding_service import HistoricalContentUnderstandingService
from capitalguard.application.services.historical_financial_candidate_service import HistoricalFinancialCandidateService
from capitalguard.application.services.historical_message_foundation_service import HistoricalMessageFoundationService
from capitalguard.application.services.historical_parser_service import HistoricalParserService
from capitalguard.application.services.historical_web_intake_service import HistoricalWebIntakeError, HistoricalWebIntakeService
from capitalguard.application.services.parsing_service import ParsingService
from capitalguard.domain.entities import UserType
from capitalguard.infrastructure.db.models import HistoricalForwardReceipt, HistoricalRecommendationDraft
from capitalguard.infrastructure.db.repository import ParsingRepository, UserRepository
from sqlalchemy import select
from tests.test_historical_evidence_ingestion_service import make_reviewed_batch

PARSER = HistoricalParserService(ParsingService(ParsingRepository))


def test_evidence_never_yields_an_entry_or_stop_reading():
    # Stage 8: local evidence marking only; entry/stop are the AI reader's.
    for text in ("Bitcoin 65000 LONG SL 60000 TP1 70000",
                 "#BTCUSDT LONG Entry 65000 Mesl 60000 TP1 70000",
                 "#BTCUSDT LONG مدخول 65000 SL 60000 TP1 70000"):
        r = PARSER.evidence(text)
        assert r.parse_status == "UNPARSED"
        assert "entry" not in r.data and "stop_loss" not in r.data and "targets" not in r.data
        assert r.data["target_tokens"] == ["70000"]


def test_real_entry_label_still_marks_target_evidence():
    r = PARSER.evidence("#BTCUSDT LONG IN 65000 SL 60000 TP1 70000")
    assert r.data["target_tokens"] == ["70000"]



def _lifecycle_kind(db_session, text):
    _, receipt = make_reviewed_batch(db_session)
    receipt.raw_text = "#BTCUSDT LONG Entry 62000"
    receipt.content_hash = "q" * 64
    foundation = HistoricalMessageFoundationService()
    first = foundation.record_receipt(db_session, receipt=receipt)
    interp = HistoricalContentUnderstandingService().interpret_revision(db_session, revision_id=first.id)
    for c in HistoricalFinancialCandidateService().extract(db_session, interpretation_id=interp.id):
        c.review_status = "ACCEPTED"
    service = HistoricalAdjudicationService()
    parent = service.adjudicate(db_session, revision_id=first.id)
    service.review(db_session, draft_id=parent.id, reviewer_user_id=99, decision="ACCEPTED")
    receipt.receiver_message_id = 77
    receipt.source_message_id = 77
    receipt.source_message_revision = 1
    receipt.raw_text = text
    receipt.content_hash = "r" * 64
    db_session.add(receipt)
    db_session.flush()
    rev = foundation.record_receipt(db_session, receipt=receipt)
    i2 = HistoricalContentUnderstandingService().interpret_revision(db_session, revision_id=rev.id)
    for c in HistoricalFinancialCandidateService().extract(db_session, interpretation_id=i2.id):
        c.review_status = "ACCEPTED"
    return service.adjudicate_lifecycle(db_session, revision_id=rev.id, related_draft_id=parent.id).draft_kind


def test_close_event_requires_whole_word(db_session):
    assert _lifecycle_kind(db_session, "Move SL to 61000, details not to be disclosed") == "SL_UPDATE"


def test_close_event_still_detected_as_word(db_session):
    assert _lifecycle_kind(db_session, "Close the trade now") == "CLOSE"


def test_cancel_and_partial_need_whole_words(db_session):
    assert _lifecycle_kind(db_session, "Move SL to 61000 uncancelled impartial") == "SL_UPDATE"


def _item(db_session, tid):
    user = UserRepository(db_session).find_or_create(telegram_id=tid, user_type=UserType.ANALYST, first_name="A4")
    svc = HistoricalWebIntakeService()
    res = svc.create_batch(db_session, requested_by_user_id=user.id, source_kind="MANUAL_ADMIN_IMPORT", input_mode="PASTE",
                           items=[{"item_key": "k", "raw_text": "BTCUSDT LONG Entry 100"}])
    return svc, user, res["batch"]["id"], res["batch"]["items"][0]["id"]


@pytest.mark.parametrize("fields", [
    {"side": "LONG", "entry": 100, "stop_loss": 110, "targets": [{"price": 120}]},   # stop above entry
    {"side": "LONG", "entry": 100, "stop_loss": 90, "targets": [{"price": 95}]},     # target below entry
    {"side": "SHORT", "entry": 100, "stop_loss": 90, "targets": [{"price": 80}]},    # short stop below entry
    {"side": "LONG", "entry": 100, "stop_loss": 90, "targets": [{"price": 110, "percentage": 60}, {"price": 120, "percentage": 60}]},
])
def test_inconsistent_correction_never_becomes_accepted(db_session, fields):
    svc, user, batch_id, item_id = _item(db_session, 940100)
    with pytest.raises(HistoricalWebIntakeError):
        svc.correct_item(db_session, batch_id=batch_id, item_id=item_id, requested_by_user_id=user.id,
                         fields={"asset": "BTCUSDT", "market": "FUTURES", **fields}, idempotency_key="a4-key-inconsistent")
    accepted = db_session.execute(select(HistoricalRecommendationDraft).where(HistoricalRecommendationDraft.status == "ACCEPTED")).scalars().all()
    assert accepted == []


def test_consistent_correction_still_accepted(db_session):
    svc, user, batch_id, item_id = _item(db_session, 940101)
    svc.correct_item(db_session, batch_id=batch_id, item_id=item_id, requested_by_user_id=user.id,
                     fields={"asset": "BTCUSDT", "market": "FUTURES", "side": "LONG", "entry": 100, "stop_loss": 90,
                             "targets": [{"price": 110, "percentage": 100}]}, idempotency_key="a4-key-consistent-ok")
    drafts = db_session.execute(select(HistoricalRecommendationDraft)).scalars().all()
    assert any(d.status == "ACCEPTED" for d in drafts)


def test_non_numeric_close_percent_is_typed_error():
    rep = FinancialConsistencyService().check(side="LONG", entry=100, stop_loss=90, targets=[{"price": 110, "close_percent": "abc"}])
    assert not rep.is_consistent and "TARGET_CLOSE_PERCENT_INVALID" in rep.errors


@pytest.mark.parametrize("text,kind", [
    ("إلغاء الصفقة", "CANCEL"),
    ("تم الإلغاء", "CANCEL"),
    ("إغلاق الصفقة", "CLOSE"),
    ("تم الإغلاق", "CLOSE"),
    ("تم وال" + "إغلاق", "CLOSE"),
    ("Close the trade now", "CLOSE"),
    ("trade CLOSED at target", "CLOSE"),
    ("Move SL to 61000, not to be disclosed", "SL_UPDATE"),
    ("Move SL to 61000 uncancelled impartial", "SL_UPDATE"),
])
def test_event_kind_bare_and_definite_arabic_forms(db_session, text, kind):
    assert _lifecycle_kind(db_session, text) == kind


@pytest.mark.parametrize("label_text", ["الدخول 65000", "دخول 65000"])
def test_arabic_entry_label_bare_and_definite(label_text):
    r = PARSER.evidence("#BTCUSDT LONG " + label_text + " SL 60000 TP1 70000")
    assert r.data["target_tokens"] == ["70000"] and "entry" not in r.data


