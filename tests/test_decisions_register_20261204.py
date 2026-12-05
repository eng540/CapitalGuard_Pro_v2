"""Decisions register (docs/DECISIONS_REGISTER.md): every decided owner item has a test, and this file guards the ones
no other test file covers. A decided item is never asked again."""
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
REGISTER = (ROOT / "docs" / "DECISIONS_REGISTER.md").read_text()


def _rows():
    body = REGISTER.split("<!-- REGISTER:BEGIN", 1)[1].split("<!-- REGISTER:END -->", 1)[0]
    rows = [tuple(c.strip() for c in ln.strip("|").split("|")) for ln in body.splitlines() if ln.startswith("| D")]
    return rows


def test_register_has_a_test_for_every_row_and_the_test_exists():
    rows = _rows()
    assert len(rows) >= 24
    for did, status, test in rows:
        assert status in {"DONE", "TODO", "PROCESS"}, did
        if status == "PROCESS":
            assert test == "process", did
            continue
        path, _, name = test.partition("::")
        f = ROOT / path
        assert f.exists(), f"{did}: {path} missing"
        if name:
            assert re.search(rf"def {re.escape(name)}\b", f.read_text()), f"{did}: {name} not in {path}"


def test_every_decision_in_the_text_has_a_row():
    ids = set(re.findall(r"^- (D\d\d) ", REGISTER, re.M))
    assert ids == {r[0] for r in _rows()}


def test_d05_no_market_entry_comparison_line():
    src = (ROOT / "src/capitalguard/interfaces/telegram/measurement_card.py").read_text()
    assert "market_entry_comparison" not in src and "had it entered at market" not in src.lower()


def test_d06_single_truth_is_never_the_default(monkeypatch):
    from capitalguard.application.services.historical_single_truth import single_truth_live, MODE_ENV
    monkeypatch.delenv(MODE_ENV, raising=False)
    assert single_truth_live() is False


def test_d07_immediate_execution_is_off():
    from capitalguard.application.services import entry_zones
    assert entry_zones.IMMEDIATE_EXECUTION_ENABLED is False


def test_d08_local_rules_reader_path_is_removed():
    # D08 (extended 2026-12-05, owner: one reading path, delete legacy): the local rules reader decides nothing —
    # no local-first path, no local-authority switch, no local fallback, no LOCAL_* outcomes. The single reading
    # path is route_text_ai_first.
    from capitalguard.application.services import historical_ai_routing as r
    assert not hasattr(r, "route_text")
    assert not hasattr(r, "local_authority_on") and not hasattr(r, "LOCAL_READER_ENABLED")
    assert not hasattr(r, "LOCAL_PARSED") and not hasattr(r, "LOCAL_KEPT")


def test_d09_retry_cycle_constants():
    from capitalguard.interfaces.telegram.historical_receipt_retry import DELAYS_SECONDS
    assert DELAYS_SECONDS == (120, 600, 1800, 3600, 7200, 14400)


def test_d19_declared_result_is_shown_separately_from_the_simulated_one():
    src = (ROOT / "src/capitalguard/interfaces/telegram/measurement_card.py").read_text()
    assert "لا يُدمجان" in src


def test_d04_unnumbered_cmp_is_an_immediate_entry_at_post_time_price():
    from datetime import datetime, timezone
    from decimal import Decimal
    from types import SimpleNamespace
    from capitalguard.application.services.market_entry import resolve_market_entry
    t = datetime(2026, 9, 4, 22, 46, tzinfo=timezone.utc)
    candles = [SimpleNamespace(open_time=t, open=Decimal("101.9"))]
    assert resolve_market_entry(candles, t) == (Decimal("101.9"), "POST_TIME_CANDLE")


def test_d16_stop_on_a_frame_means_candle_close_on_that_frame():
    from capitalguard.application.services.stop_close_evidence import stop_close_in_text, stop_frame_timeframe
    assert stop_frame_timeframe("SOLUSDT\n🔘الدخول بالسعر الحالي\n🔻الوقف فريم يوم") == "1d"
    assert stop_frame_timeframe("stop on daily timeframe 97.5") == "1d"
    assert stop_frame_timeframe("SL on the 4H frame 2.08") == "4h"
    assert stop_close_in_text("stop on daily timeframe 97.5", "1d")
    # not a frame statement: a timeframe word beside a stop with no frame word, or a frame with no stop
    assert stop_frame_timeframe("SL 0.45 daily target") is None
    assert stop_frame_timeframe("chart on daily timeframe\nSL 0.45") is None
