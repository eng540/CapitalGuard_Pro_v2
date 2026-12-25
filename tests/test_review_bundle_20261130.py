import pytest
from capitalguard.application.services.historical_forwarding_service import _safe_validation_reason
from capitalguard.application.services.historical_signal_service import HistoricalSignalValidationError
from capitalguard.interfaces.telegram.leverage_text import extract_leverage


def test_validation_reason_logged_only_for_our_validation_error():
    assert _safe_validation_reason(HistoricalSignalValidationError("bad interval")) == "bad interval"
    assert _safe_validation_reason(ValueError("secret payload")) == "-"
    assert _safe_validation_reason(RuntimeError("token=abc")) == "-"


@pytest.mark.parametrize("text,exp", [("BTC long 20x", 20), ("x25 entry", 25), ("Leverage: 10", 10), ("رافعة 15", 15)])
def test_leverage_formats(text, exp):
    assert extract_leverage(text) == f"{exp}x"


def test_leverage_conflict_or_absent_gives_none():
    assert extract_leverage("20x and leverage 10") is None
    assert extract_leverage("no lev here") is None


# ---- behavior tests (replace the weak source-level ones above) ----
from decimal import Decimal
from datetime import datetime, timezone
from types import SimpleNamespace

from capitalguard.interfaces.telegram import presentation_adapter as pa


def _all_text(view):
    return getattr(view, "text", "")


def test_single_card_shows_leverage_and_duplicate_label_only_when_given():
    cand = {"asset": "BTCUSDT", "side": "LONG", "entry": "64200", "stop_loss": "63100",
            "targets": [{"price": "65500", "percentage": 100}], "leverage": "20x"}
    with_it = pa.build_single_result_card(cand, possible_duplicate_of="R-000012")
    without = pa.build_single_result_card({**cand, "leverage": None})
    assert "الرافعة: <code>20x</code>" in with_it.text
    assert "قد تكون مكررة لصفقة سابقة (R-000012)" in with_it.text
    assert "الرافعة" not in without.text and "مكررة" not in without.text
    # label only: actions are identical with and without the label
    assert with_it.actions == pa.build_single_result_card(cand).actions


def test_batch_summary_label_rename_leverage_and_duplicate_line():
    summary = {"total_records": 1, "complete_records": 1, "incomplete_records": 0}
    items = [{"asset": "ETHUSDT", "side": "SHORT", "entry": "3000", "stop_loss": "3100", "leverage": "10x",
              "_possible_duplicate_of": "R-000003"}]
    text = pa.build_batch_summary(summary, extracted_items=items).text
    assert "مكتملة القراءة: 1" in text  # F face wording
    # Stage 6: the summary is a count header; leverage and the duplicate
    # line live on the per-item card that follows it.
    assert "بطاقة لكل توصية تلي هذا الملخص" in text and "R-000003" not in text
    card = pa.build_single_result_card(
        {**items[0], "market": "FUTURES", "targets": [{"price": "2900", "close_percent": 100}]},
        temporal_route="HISTORICAL_CANDIDATE",
        possible_duplicate_of=items[0]["_possible_duplicate_of"]).text
    plain_card = card.translate(dict.fromkeys(map(ord, "\u2066\u2069")))
    assert "الرافعة Leverage: <code>10x</code>" in plain_card and "R-000003" in plain_card
    plain = pa.build_single_result_card(
        {**items[0], "market": "FUTURES", "leverage": None,
         "targets": [{"price": "2900", "close_percent": 100}]},
        temporal_route="HISTORICAL_CANDIDATE").text
    assert "رافعة" not in plain and "مكررة" not in plain


def _sqlite_session():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from capitalguard.infrastructure.db.models.historical_signal import HistoricalSignal
    eng = create_engine("sqlite://")
    HistoricalSignal.__table__.create(eng)
    return Session(eng), HistoricalSignal


def _sig(M, i, **kw):
    d = dict(id=i, public_ref=f"R-{i:06d}", evidence_id=1, analyst_id=7, channel_id=5, asset="BTCUSDT", side="LONG", entry=Decimal("69158"),
             stop_loss=Decimal("69000"), decision_timestamp=datetime(2026, 1, 1, tzinfo=timezone.utc))
    d.update(kw)
    return M(**d)


def test_duplicate_label_marks_only_same_asset_side_entry_stop_and_blocks_nothing():
    from capitalguard.interfaces.telegram.historical_forwarding_handler import _label_possible_duplicates
    s, M = _sqlite_session()
    s.add_all([_sig(M, 1), _sig(M, 2), _sig(M, 3, entry=Decimal("1")), _sig(M, 4, side="SHORT"),
               _sig(M, 5, asset="ETHUSDT"), _sig(M, 6, stop_loss=Decimal("2"))])
    s.flush()
    items = [{"_replay": {"signal_id": i}} for i in range(1, 7)]
    _label_possible_duplicates(s, items)
    got = [it.get("_possible_duplicate_of") for it in items]
    assert got == [None, "R-000001", None, None, None, None]
    assert len(items) == 6  # nothing removed


def test_duplicate_label_failure_leaves_items_unlabeled():
    from capitalguard.interfaces.telegram.historical_forwarding_handler import _label_possible_duplicates

    class Boom:
        def get(self, *a, **k):
            raise RuntimeError("db down")
    items = [{"_replay": {"signal_id": 2}}]
    _label_possible_duplicates(Boom(), items)
    assert "_possible_duplicate_of" not in items[0]


def test_pin_success_message_is_html_and_escapes():
    from capitalguard.application.services.creation_service import build_pin_success_message
    m = build_pin_success_message("BTC<USDT", "ACTIVE", "▶️")
    assert "حُفظت توصية" in m and "مراقبتها" in m and "مفعّلة" in m and "ACTIVE" not in m and "BTC<USDT" not in m
    assert "**" not in m
    assert "BTC&lt;USDT" in m and "BTC<USDT" not in m


def test_duplicate_label_is_scoped_to_same_analyst_and_channel():
    from capitalguard.interfaces.telegram.historical_forwarding_handler import _label_possible_duplicates
    s, M = _sqlite_session()
    s.add_all([_sig(M, 1), _sig(M, 2, analyst_id=8), _sig(M, 3, channel_id=6), _sig(M, 4), _sig(M, 5, analyst_id=None)])
    s.flush()
    items = [{"_replay": {"signal_id": i}} for i in range(1, 6)]
    _label_possible_duplicates(s, items)
    assert [it.get("_possible_duplicate_of") for it in items] == [None, None, None, "R-000001", None]


def test_duplicate_label_error_runs_in_savepoint_and_caller_session_survives():
    from capitalguard.interfaces.telegram.historical_forwarding_handler import _label_possible_duplicates
    s, M = _sqlite_session()
    s.add_all([_sig(M, 1), _sig(M, 2)])
    s.flush()
    calls = {"nested": 0}
    real = s.begin_nested

    def spy():
        calls["nested"] += 1
        return real()
    s.begin_nested = spy
    real_exec = s.execute
    def boom(*a, **k):
        raise RuntimeError("db error")
    s.execute = boom
    items = [{"_replay": {"signal_id": 2}}]
    _label_possible_duplicates(s, items)
    s.execute = real_exec
    assert calls["nested"] >= 1 and "_possible_duplicate_of" not in items[0]
    assert s.query(M).count() == 2  # session still usable, rows intact


@pytest.mark.parametrize("text", ["TP1 2x reward", "x3 targets hit", "risk 1 reward 3x", "TP2 3x", "targets 2x"])
def test_leverage_not_taken_from_reward_or_target_text(text):
    assert extract_leverage(text) is None


def test_leverage_still_read_in_real_forms():
    assert extract_leverage("BTCUSDT LONG 20x isolated") == "20x"
    assert extract_leverage("Leverage x10") == "10x"
    assert extract_leverage("Cross 25X") == "25x"


def test_only_our_static_bounds_messages_are_logged_for_a_value_error():
    from capitalguard.application.services.historical_forwarding_service import _safe_validation_reason
    assert _safe_validation_reason(ValueError("Historical bounds are invalid")) == "Historical bounds are invalid"
    assert _safe_validation_reason(ValueError("Historical bounds must be timezone-aware")).startswith("Historical bounds")
    assert _safe_validation_reason(ValueError("token abc123")) == "-"
