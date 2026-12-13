"""Chart-reading gate: reply validation (offline)."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ai_service"))

from services.chart_reading.gate import classify_reply  # noqa: E402
from services.chart_reading.models import GateKind  # noqa: E402


def test_labeled_signal_verdict():
    v = classify_reply({"kind": "labeled_signal"})
    assert v.kind is GateKind.LABELED_SIGNAL


def test_chart_analysis_verdict():
    v = classify_reply({"kind": "chart_analysis"})
    assert v.kind is GateKind.CHART_ANALYSIS


def test_neither_verdict():
    v = classify_reply({"kind": "neither"})
    assert v.kind is GateKind.NEITHER


@pytest.mark.parametrize("bad", [None, "chart_analysis", 42, [], {"kind": "chart"},
                                 {"kind": ""}, {"other": "chart_analysis"}])
def test_malformed_replies_are_neither_never_guessed(bad):
    v = classify_reply(bad)
    assert v.kind is GateKind.NEITHER
    assert v.reason == "malformed_reply"
