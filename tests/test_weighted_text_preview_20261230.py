"""Weighted text preview observations 2026-12-30 (preview only, no creation).

1. A stated average line between two weighted legs is derived from the
   carried legs, not an unread number demanding confirmation.
3. Target shares written ``@50.0`` bind as share evidence exactly like
   ``50%``; a gain percent beside them never wins over the @ share.
4. The evidence-source label never stands in for a named unread blocker:
   free text and the structured template name the same specific reason.
"""
from decimal import Decimal

from capitalguard.application.services.correction_blockers import _written_target_shares
from capitalguard.application.services.historical_ai_routing import _mark_stated_splits
from capitalguard.application.services.historical_reading_completeness import unread_numbers
from capitalguard.application.services.historical_structured_review import _target_share_evidence
from capitalguard.interfaces.telegram import text_signal_handler as tsh

TEXT = (
    "BTCUSDT LONG Futures\n"
    "Entry: 48500 @50, 48400 @50\n"
    "Average: 48450\n"
    "Stop: 47800\n"
    "TP1: 49400 @50.0\n"
    "TP2: 49900 @50.0"
)
READING = {
    "asset": "BTCUSDT", "side": "LONG", "entry": 48500, "stop_loss": 47800,
    "targets": [{"price": 49400, "close_percent": 50.0},
                {"price": 49900, "close_percent": 50.0}],
    "entry_levels": [{"price": 48500, "weight_pct": 50},
                     {"price": 48400, "weight_pct": 50}],
}


def test_stated_average_of_carried_legs_is_not_unread():
    assert unread_numbers(TEXT, READING) == []


def test_average_line_with_wrong_value_still_flags():
    wrong = TEXT.replace("Average: 48450", "Average: 48460")
    assert unread_numbers(wrong, READING) == ["48460"]


def test_unlabelled_midpoint_level_still_flags():
    # Only a labelled average is derived; a bare midpoint could be a leg.
    bare = TEXT.replace("Average: 48450", "48450")
    assert unread_numbers(bare, READING) == ["48450"]


def test_at_shares_bind_as_target_share_evidence():
    info = _target_share_evidence(TEXT, READING)
    assert info["bound"] == [Decimal("50.0"), Decimal("50.0")]
    assert info["conflicting"] is False
    assert info["share_explicit"] is True


def test_at_shares_are_observed_printed_shares():
    marked = _mark_stated_splits(dict(READING), TEXT)
    assert [t["pct_observed"] for t in marked["targets"]] == [True, True]


def test_at_share_wins_over_gain_percent_beside_it():
    text = "TP1: 49400 (2.06%) @50.0\nTP2: 49900 (3.09%) @50.0"
    assert _written_target_shares({"raw_text": text},
                                   [Decimal(49400), Decimal(49900)]) == [Decimal("50.0")] * 2


def _preview(**kw):
    preview = {
        "pid": "p", "asset": "BTCUSDT", "side": "LONG", "market": "Futures",
        "entry": 48500, "stop_loss": 47800, "order_type": "LIMIT",
        "targets": [{"price": 49400, "close_percent": 50},
                    {"price": 49900, "close_percent": 50}],
        "entry_terms": [{"price": 48500, "weight": 50},
                        {"price": 48400, "weight": 50}],
        "entry_kind": "LADDER", "raw_text": TEXT,
    }
    preview.update(kw)
    return preview


def test_weighted_preview_has_no_blockers():
    assert tsh.preview_blockers(_preview()) == []


def test_unread_number_names_itself_without_evidence_label():
    blockers = tsh.preview_blockers(_preview(unread_numbers=["48450"]))
    assert any("لم تحملها القراءة" in b for b in blockers)
    assert not any("مصدر الأدلة غير متاح" in b for b in blockers)
