from capitalguard.interfaces.telegram.presentation_adapter import _format_targets


def test_stated_share_is_shown():
    t = [{"price": "70300", "close_percent": 40.0, "pct_observed": True},
         {"price": "70500", "close_percent": 60.0, "pct_observed": True}]
    out = _format_targets(t)
    assert "TP1: 70300 (40%)" in out and "TP2: 70500 (60%)" in out


def test_unstated_share_not_shown():
    t = [{"price": "70300", "close_percent": 50.0, "pct_observed": False},
         {"price": "70500", "close_percent": 50.0, "pct_observed": False}]
    assert "%" not in _format_targets(t)


def test_bad_share_values_skip_suffix():
    for bad in ("abc", float("nan"), float("inf"), None):
        t = [{"price": "1", "close_percent": bad, "pct_observed": True}]
        assert "%" not in _format_targets(t)


def test_share_formatting():
    t = [{"price": "1", "close_percent": 33.3333, "pct_observed": True},
         {"price": "2", "close_percent": 100, "pct_observed": True}]
    out = _format_targets(t)
    assert "(33.3333%)" in out and "(100%)" in out

