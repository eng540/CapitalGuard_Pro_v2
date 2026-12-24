"""F-71: forward-review intake/recovery rebuilds targets from structured values.

A stored close_percent of None used to become the text "None" in a
'price@percent' round-trip and parse_targets_list then dropped that target, so
a recovered session could confirm fewer targets than the card showed before a
restart.
"""
from decimal import Decimal

from capitalguard.interfaces.telegram.parsers import targets_from_structured
from capitalguard.interfaces.telegram.forward_parsing_handler import _hydrate_review_data


def test_none_close_percent_keeps_its_target():
    raw = [
        {"price": "105", "close_percent": None},
        {"price": "110", "close_percent": 0},
        {"price": "120", "close_percent": 50.0},
    ]
    targets = targets_from_structured(raw)
    assert len(targets) == 3
    assert [t["price"] for t in targets] == [Decimal("105"), Decimal("110"), Decimal("120")]
    assert [t["close_percent"] for t in targets] == [None, 0.0, 50.0]  # unstated stays unstated (D)


def test_single_target_none_percent_stays_unstated():
    targets = targets_from_structured([{"price": "61000", "close_percent": None}])
    assert targets == [{"price": Decimal("61000"), "close_percent": None}]


def test_all_zero_percents_close_at_last_target():
    """Pins the all-zero -> last-target-100% convention for multi-target restores
    (same convention parse_targets_list applies to token input)."""
    targets = targets_from_structured([{"price": "100", "close_percent": 0}, {"price": "110", "close_percent": 0.0}])
    assert [t["close_percent"] for t in targets] == [0.0, 100.0]


def test_explicit_shares_survive_verbatim():
    raw = [{"price": "100", "close_percent": 30}, {"price": "110", "close_percent": 70}]
    targets = targets_from_structured(raw)
    assert [t["close_percent"] for t in targets] == [30.0, 70.0]


def test_invalid_price_is_skipped_not_zeroed():
    targets = targets_from_structured([{"price": "abc", "close_percent": 50}, {"price": "110", "close_percent": 50}])
    assert [t["price"] for t in targets] == [Decimal("110")]


def test_non_finite_or_out_of_range_percent_defaults_to_zero():
    targets = targets_from_structured([{"price": "100", "close_percent": float("nan")}, {"price": "110", "close_percent": 50}])
    assert [t["close_percent"] for t in targets] == [0.0, 50.0]
    targets = targets_from_structured([{"price": "100", "close_percent": 250}, {"price": "110", "close_percent": 50}])
    assert [t["close_percent"] for t in targets] == [0.0, 50.0]


def test_empty_and_missing_inputs():
    assert targets_from_structured(None) == []
    assert targets_from_structured([]) == []
    assert targets_from_structured("61000") == []


def test_hydrate_review_data_from_stored_attempt_shape():
    stored = {
        "asset": "BTCUSDT",
        "side": "LONG",
        "entry": "60000",
        "stop_loss": "59000",
        "targets": [{"price": "61000", "close_percent": None}, {"price": "62000", "close_percent": 100.0}],
    }
    data = _hydrate_review_data(stored)
    assert data["asset"] == "BTCUSDT"
    assert data["entry"] == Decimal("60000")
    assert len(data["targets"]) == 2
    assert data["targets"][0]["close_percent"] is None
    assert data["targets"][1]["close_percent"] == 100.0


def test_targets_from_structured_drops_nonpositive_prices():
    """F-71 follow-up (F71d): a target with price 0 or negative is dropped, not
    rebuilt."""
    from capitalguard.interfaces.telegram.parsers import targets_from_structured
    targets = targets_from_structured([
        {"price": "0", "close_percent": 50},
        {"price": "-5", "close_percent": 50},
        {"price": "61000", "close_percent": 50},
    ])
    assert [str(t["price"]) for t in targets] == ["61000"]
