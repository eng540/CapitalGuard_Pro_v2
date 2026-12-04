from capitalguard.application.services.historical_signal_materialization_service import assume_equal_split
from capitalguard.interfaces.telegram.presentation_adapter import _split_assumed, _split_not_stated


def _tv(n):
    return [{"price": str(i), "close_percent": 0, "pct_observed": False, "index": i} for i in range(1, n + 1)]


def test_four_targets_25_each():
    t = _tv(4)
    assert assume_equal_split(t, "BTC long entry 1 SL 0 TP1 1 TP2 2")
    assert [x["close_percent"] for x in t] == [25.0] * 4 and all(x["pct_assumed"] for x in t)


def test_five_targets_20_each():
    t = _tv(5)
    assume_equal_split(t, "x")
    assert [x["close_percent"] for x in t] == [20.0] * 5


def test_three_targets_sum_exactly_100():
    t = _tv(3)
    assume_equal_split(t, "x")
    assert round(sum(x["close_percent"] for x in t), 6) == 100.0


def test_stated_33_each_stays_unconfirmed():
    t = _tv(3)
    assert not assume_equal_split(t, "TP1 0.1 (33%)\nTP2 0.2 (33%)\nTP3 0.3 (33%)")
    assert all("pct_assumed" not in x and x["close_percent"] == 0 for x in t)


def test_stated_50_20_30_untouched():
    t = _tv(3)
    assert not assume_equal_split(t, "50% / 20% / 30%")


def test_signed_gain_percent_is_not_a_share():
    t = _tv(2)
    assert assume_equal_split(t, "TP1 +2.5% TP2 +5%")


def test_single_target_not_changed():
    t = _tv(1)
    assert not assume_equal_split(t, "x")


def test_card_label_assumed_vs_unconfirmed():
    t = _tv(4)
    assume_equal_split(t, "x")
    assert _split_assumed(t) and not _split_assumed(_tv(4))
    assert _split_not_stated(_tv(4))
