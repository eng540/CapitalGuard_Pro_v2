from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from capitalguard.application.services.historical_channel_classification import (
    ANALYSIS_WITHOUT_NUMBERS, classify_message, summarize_observed_receipts,
)


@pytest.fixture
def projection():
    return {
        "status": "SUCCESS",
        "canonical": {"asset": "TESTUSDT", "direction": "LONG", "entry": "100", "stop_loss": "90", "targets": [{"price": "120", "close_percent": 100}]},
    }


def test_strict_and_zone_labels_require_consistent_terms(projection):
    assert classify_message("fixture", projection)["kind"] == "COMPLETE"
    projection["canonical"]["entry_high"] = "110"
    result = classify_message("fixture", projection)
    assert result["kind"] == "ENTRY_ZONE" and result["full_hit_cohort_candidate"]
    projection["canonical"]["entry_high"] = "125"
    assert classify_message("fixture", projection)["kind"] == "REVIEW_REQUIRED"


def test_nonfinite_wrong_side_provisional_and_conflict_are_not_full_hit(projection):
    projection["reading_provisional"] = True
    projection["kind"] = "COMPLETE"  # A proposed verdict isn't an authority.
    assert not classify_message("fixture", projection)["full_hit_cohort_candidate"]
    projection["reading_provisional"] = False
    projection["conflicting_fields"] = ["entry"]
    assert classify_message("fixture", projection)["kind"] == "REVIEW_REQUIRED"
    projection["conflicting_fields"] = []
    for bad in ("NaN", "Infinity", "0", "95", True):
        projection["canonical"]["targets"] = [bad]
        assert not classify_message("fixture", projection)["full_hit_cohort_candidate"]


def test_no_stated_stop_never_counts_as_full_hit(projection):
    projection["status"] = "INCOMPLETE"
    projection["missing_fields"] = ["stop_loss"]
    projection["canonical"]["stop_loss"] = None
    result = classify_message("Entry 100\nTP1: 120", projection)
    assert result["kind"] == "NO_STATED_STOP" and result["risk"] == "UNDEFINED"
    assert not result["full_hit_cohort_candidate"]
    assert classify_message("Entry 100\nTP1: 120\nSL unreadable", projection)["kind"] == "REVIEW_REQUIRED"
    assert classify_message("Entry 100\nTP1: 120", projection, has_media=True)["kind"] == "REVIEW_REQUIRED"


def test_return_target_candidate_not_leverage_or_close_allocation(projection):
    result = classify_message("Entry: 100\nTP1: ١٠٪", projection)
    assert result["kind"] == "PERCENT_TARGET" and not result["full_hit_cohort_candidate"]
    assert classify_message("TP1: 120 (30%)\nLeverage: 10x", projection)["kind"] == "COMPLETE"
    assert classify_message("TP1: 120 @ 30%", projection)["kind"] == "COMPLETE"
    assert not any(value == "110" for value in result.values())  # Never converts or guesses the basis in this seam.


def test_no_numbers_and_claim_are_not_simulation_results():
    assert classify_message("تحليل: السوق ضعيف")["kind"] == ANALYSIS_WITHOUT_NUMBERS
    assert classify_message("تحليل: السوق قرب ١٠٠")["kind"] == "REVIEW_REQUIRED"
    assert classify_message("Market analysis without figures", has_media=True)["kind"] == "REVIEW_REQUIRED"
    result = classify_message("Target reached", {"claim_comparison": "MATCH", "full_hit_cohort_candidate": True})
    assert result["kind"] == "SUCCESS_CLAIM"
    assert result["claim_comparison"] == "ORIGINAL_NOT_VERIFIED" and not result["full_hit_cohort_candidate"]


def _receipt(key, *, original=1, revision=0, owner=4, channel=-100, status="STAGED", content_hash="same", source_time=None, kind=None):
    return SimpleNamespace(
        id=key, source_message_id=original, source_message_revision=revision,
        forwarding_user_id=owner, source_chat_id=channel, source_origin_type="CHANNEL",
        source_message_timestamp=source_time or datetime(2025, 1, 1, tzinfo=timezone.utc),
        source_edit_date=None, validation_status=status, content_hash=content_hash,
        metadata_json={"channel_message_classification": {"kind": kind, "scenarios": [{}, {}, {}]}} if kind else {},
    )


def test_cohort_is_source_scoped_deduplicated_and_counts_unclassified():
    receipts = [
        _receipt(1, kind=ANALYSIS_WITHOUT_NUMBERS), _receipt(2, status="DUPLICATE"), _receipt(3, original=2),
        _receipt(4, original=3, owner=5), _receipt(5, original=4, channel=-101),
        _receipt(6, original=5, status="REJECTED_CHANNEL"),
    ]
    result = summarize_observed_receipts(receipts, source_chat_id=-100, owner_id=4)
    assert result == {
        "scope": "OBSERVED_AUTHORIZED_BATCH_ONLY", "observed_messages": 2,
        "counts": {ANALYSIS_WITHOUT_NUMBERS: 1, "UNCLASSIFIED": 1},
        "analysis_without_numbers_count": 1, "observed_analysis_without_numbers_pct": "50.0000",
        "complete_channel_history": False,
    }


def test_cohort_never_reuses_stale_label_for_edit_or_conflict():
    old = _receipt(1, kind=ANALYSIS_WITHOUT_NUMBERS)
    edit = _receipt(2, revision=1, content_hash="different")
    assert summarize_observed_receipts([old, edit], source_chat_id=-100, owner_id=4)["counts"] == {"UNCLASSIFIED": 1}
    edit.metadata_json = {"channel_message_classification": {"kind": "COMPLETE"}}
    conflicting = _receipt(3, revision=1, content_hash="third")
    assert summarize_observed_receipts([old, edit, conflicting], source_chat_id=-100, owner_id=4)["counts"] == {"UNCLASSIFIED": 1}
    assert summarize_observed_receipts([], source_chat_id=-100, owner_id=4)["observed_analysis_without_numbers_pct"] is None


def test_cohort_compares_decision_times_in_utc():
    base = datetime(2025, 1, 1, 12, tzinfo=timezone.utc)
    newer = (base + timedelta(minutes=1)).astimezone(timezone(timedelta(hours=-7)))
    receipts = [_receipt(1, source_time=base, kind=ANALYSIS_WITHOUT_NUMBERS),
                _receipt(2, source_time=newer, content_hash="edit", kind="REVIEW_REQUIRED")]
    assert summarize_observed_receipts(receipts, source_chat_id=-100, owner_id=4)["counts"] == {"REVIEW_REQUIRED": 1}
