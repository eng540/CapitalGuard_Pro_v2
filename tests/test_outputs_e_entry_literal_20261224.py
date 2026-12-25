"""E entry notes: literal share precision before float; bare = unstated."""
from decimal import Decimal

import pytest

from capitalguard.application.services.parsing_service import ParsingService
from capitalguard.domain.value_objects import SHARE_PRECISION_REFUSAL_AR
from capitalguard.infrastructure.db.repository import ParsingRepository
from capitalguard.interfaces.telegram.parsers import (
    editor_format_error, parse_editor_command, parse_rec_command,
    parse_targets_list, rec_format_error, targets_from_structured,
)


def test_bare_target_beside_written_share_is_unstated_not_zero():
    targets = parse_targets_list(["1950@25", "1900"])
    assert [t["close_percent"] for t in targets] == [25.0, None]
    targets = parse_targets_list(["1950", "1900@25"])
    assert [t["close_percent"] for t in targets] == [None, 25.0]


def test_all_bare_keeps_established_convention():
    assert [t["close_percent"] for t in parse_targets_list(["1950", "1900"])] == [0.0, 100.0]


def test_deliberate_unstated_marker():
    assert [t["close_percent"] for t in parse_targets_list(["1950@-", "1900@50"])] == [None, 50.0]


@pytest.mark.parametrize("token", ["1950@99.999", "1950@50.000000000000001", "1950@0.001"])
def test_finer_literal_share_refused_before_float_collapse(token):
    with pytest.raises(ValueError, match="0.01%"):
        parse_targets_list([token, "1900@50"])
    with pytest.raises(ValueError, match="0.01%"):
        parse_targets_list([token], strict=True)


def test_storable_literal_share_passes():
    assert [t["close_percent"] for t in parse_targets_list(["1950@99.95", "1900"])] == [99.95, None]
    assert [t["close_percent"] for t in parse_targets_list(["1950@50.00", "1900@50.0"])] == [50.0, 50.0]


def test_rec_and_editor_refuse_finer_share_with_arabic_reason():
    assert parse_rec_command("ETHUSDT LONG 1900 1800 1950@99.999") is None
    assert SHARE_PRECISION_REFUSAL_AR in rec_format_error("ETHUSDT LONG 1900 1800 1950@99.999")
    text = "الأصل: ETHUSDT\nالاتجاه: LONG\nالدخول: 1900\nوقف الخسارة: 1800\nالأهداف: 1950@99.999"
    assert parse_editor_command(text) is None
    assert SHARE_PRECISION_REFUSAL_AR in editor_format_error(text)


def test_core_evidence_parser_preserves_literal_and_unstated():
    parse = ParsingService(ParsingRepository)._parse_targets_list
    targets = parse(["1950@25", "1900"], mark_observed=True)
    assert targets[0]["close_percent"] == Decimal("25")
    assert targets[1]["close_percent"] is None and targets[1]["pct_observed"] is False
    legacy = parse(["1950@50.000000000000001", "1900@49.999"])
    assert legacy[0]["close_percent"] == Decimal("50.000000000000001")
    assert legacy[1]["close_percent"] == Decimal("49.999")


def test_structured_restore_preserves_unstated_and_literal():
    targets = targets_from_structured([
        {"price": "1950", "close_percent": 25},
        {"price": "1900", "close_percent": None},
    ])
    assert [t["close_percent"] for t in targets] == [25.0, None]
    legacy = targets_from_structured([{"price": "1950", "close_percent": "50.000000000000001"}])
    assert legacy[0]["close_percent"] == Decimal("50.000000000000001")


def test_management_stage_and_confirm_preserve_unstated():
    from capitalguard.interfaces.telegram.management_handlers import (
        _confirm_pending_targets, _stage_pending_targets,
    )
    from capitalguard.interfaces.telegram.parsers import normalize_edit_targets_text
    staged = _stage_pending_targets(parse_targets_list(normalize_edit_targets_text("1950@25 1900")))
    assert staged == [{"price": "1950", "close_percent": "25.0"},
                      {"price": "1900", "close_percent": None}]
    confirmed = _confirm_pending_targets(staged)
    assert confirmed[0]["close_percent"] == Decimal("25.0")
    assert confirmed[1]["close_percent"] is None


def test_miniapp_draft_editor_accepts_bare_target_unstated():
    from capitalguard.interfaces.telegram.text_signal_handler import _weights
    rows = _weights("1950@25 1900", max_rows=12, allow_unstated=True)
    assert rows[0][1] == Decimal("25") and rows[1][1] is None


def test_miniapp_precision_refusal_before_total():
    from capitalguard.interfaces.telegram.text_signal_handler import _weights
    with pytest.raises(ValueError, match="0.01%"):
        _weights("1950@99.950000000000001 1900@0.05",
                 max_rows=12, allow_unstated=True)
