"""Stage-1 owner decision 2026-12-22 supersedes the applied equal-split
default: equal split is a separate labeled scenario outside the official
result/denominator and is never written into stored target levels."""
from capitalguard.application.services.historical_signal_materialization_service import assume_equal_split
from capitalguard.interfaces.telegram.presentation_adapter import _split_assumed, _split_not_stated


def _tv(n):
    return [{"price": str(i), "close_percent": None, "pct_observed": False, "index": i} for i in range(1, n + 1)]


def test_equal_split_is_never_applied_to_stored_targets():
    for n in (2, 3, 4, 5):
        t = _tv(n)
        assert not assume_equal_split(t, "BTC long entry 1 SL 0 TP1 1 TP2 2")
        assert all(x["close_percent"] is None and "pct_assumed" not in x for x in t)


def test_stated_shares_untouched():
    t = _tv(3)
    assert not assume_equal_split(t, "TP1 0.1 (33%)\nTP2 0.2 (33%)\nTP3 0.3 (33%)")
    assert not assume_equal_split(t, "50% / 20% / 30%")


def test_signed_gain_percent_is_not_a_share():
    t = _tv(2)
    assert not assume_equal_split(t, "TP1 +2.5% TP2 +5%")


def test_single_target_not_changed():
    assert not assume_equal_split(_tv(1), "x")


def test_card_label_assumed_vs_unconfirmed():
    assert not _split_assumed(_tv(4))
    assert _split_not_stated(_tv(4))
