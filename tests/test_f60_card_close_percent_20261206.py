"""F-60: the review card shows each target's close percent.

_format_targets reads percentage/allocation first and falls back to
close_percent. The fallback is withheld only when the parser explicitly marked
the share as not stated (pct_observed is False); data with no provenance key
(forward/review card targets) shows the allocation it carries.
"""
from decimal import Decimal

from capitalguard.interfaces.telegram.presentation_adapter import _format_targets


def test_close_percent_without_provenance_is_shown():
    targets = [
        {"price": Decimal("160"), "close_percent": 50.0},
        {"price": Decimal("170"), "close_percent": 50.0},
    ]
    out = _format_targets(targets)
    assert "TP1: 160 (50%)" in out
    assert "TP2: 170 (50%)" in out


def test_percentage_key_still_wins():
    targets = [{"price": Decimal("160"), "percentage": "25.0", "close_percent": 50.0}]
    out = _format_targets(targets)
    assert "(25.0%)" in out


def test_unobserved_share_stays_hidden():
    targets = [
        {"price": Decimal("160"), "close_percent": 50.0, "pct_observed": False},
        {"price": Decimal("170"), "close_percent": 50.0, "pct_observed": False},
    ]
    out = _format_targets(targets)
    assert "%" not in out
    assert "TP1: 160" in out


def test_observed_share_is_shown():
    targets = [{"price": Decimal("160"), "close_percent": 50.0, "pct_observed": True}]
    out = _format_targets(targets)
    assert "(50%)" in out


def test_non_finite_close_percent_is_ignored():
    targets = [{"price": Decimal("160"), "close_percent": float("nan")}]
    out = _format_targets(targets)
    assert "nan" not in out.lower()
    assert "TP1: 160" in out
