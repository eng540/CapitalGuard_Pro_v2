import logging
import runpy
from pathlib import Path

import pytest

from capitalguard.interfaces.formatting.arabic_user_copy import REPLAY_COVERAGE
from capitalguard.interfaces.telegram.presentation_adapter import build_single_result_card

ROOT = Path(__file__).resolve().parents[1]
SYNTHETIC_TERMS = {"asset": "LABTEST", "side": "LONG", "entry": "100.50", "stop_loss": "96.25",
                   "targets": [{"price": "108.75", "percentage": 100}]}


def test_web_dictionary_is_the_exact_generated_mirror():
    runpy.run_path(str(ROOT / "scripts/generate_arabic_user_copy.py"))["generate"](True)


def make_card(**replay):
    return build_single_result_card(
        SYNTHETIC_TERMS,
        temporal_route="HISTORICAL_CANDIDATE",
        allowed_actions=["IMPORT_HISTORICAL", "DISMISS"],
        callback_data_factory=lambda action: f"fixture:{action}",
        replay_result={"replay_status": "PARTIAL_WINDOW", **replay},
    )


def test_partial_card_has_plain_warning_labeled_numbers_times_and_untouched_actions():
    card = make_card(coverage_status="PARTIAL_WINDOW", coverage_ratio="0.375",
                     coverage_start="2026-12-14T09:00:00+00:00",
                     coverage_end="2026-12-14T12:00:00+00:00")
    for key in ("heading", "consequence", "statusLabel", "ratioLabel", "fromLabel", "throughLabel", "noRetryExplain"):
        assert REPLAY_COVERAGE[key] in card.text
    assert "PARTIAL_WINDOW" not in card.text and "G6" not in card.text
    assert "37.50%" in card.text
    for term in ("100.50", "96.25", "108.75", "2026-12-14T09:00:00+00:00", "2026-12-14T12:00:00+00:00"):
        assert term in card.text
    assert [button.callback_data for row in card.reply_markup.inline_keyboard for button in row] == [
        "fixture:IMPORT_HISTORICAL", "fixture:DISMISS",
    ]


@pytest.mark.parametrize("ratio", [None, float("nan"), 2, -1, True, "bad"])
def test_unknown_and_malformed_evidence_not_displayed_as_known_or_as_zero(ratio):
    card = make_card(replay_status="REPLAY_PARTIAL", coverage_status="<PRIVATE-CODE>", coverage_ratio=ratio)
    assert REPLAY_COVERAGE["unknownStatus"] in card.text and REPLAY_COVERAGE["unknownRatio"] in card.text
    assert "PRIVATE-CODE" not in card.text and "0.00%" not in card.text


def test_malformed_coverage_ratio_keeps_unknown_display_and_logs_only_exception_type(caplog):
    module = "capitalguard.interfaces.telegram.presentation_adapter"
    raw_ratio = "private synthetic invalid ratio"
    with caplog.at_level(logging.DEBUG, logger=module):
        card = make_card(coverage_ratio=raw_ratio)

    records = [r for r in caplog.records if "presentation_adapter:replay_coverage_ratio" in r.getMessage()]
    assert len(records) == 1
    assert "ValueError" in records[0].getMessage()
    assert records[0].exc_info is None
    assert REPLAY_COVERAGE["unknownRatio"] in card.text
    assert raw_ratio not in card.text and raw_ratio not in caplog.text
