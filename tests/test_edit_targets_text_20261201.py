from decimal import Decimal as D

import pytest

from capitalguard.interfaces.telegram.parsers import normalize_edit_targets_text as norm, parse_targets_list


def _parse(t):
    return [(x["price"], x["close_percent"]) for x in parse_targets_list(norm(t))]


@pytest.mark.parametrize("text", [
    "91k@50 93k@50", "91k@50, 93k@50", "91k @ 50 , 93k @ 50", "91k@50% 93k@50%", "91k 50% 93k 50%", "91k 50%, 93k 50%",
])
def test_fifty_fifty_edit_gives_exactly_two_targets_with_fifty_each(text):
    assert _parse(text) == [(D("91000"), 50.0), (D("93000"), 50.0)]


def test_old_handler_behavior_was_the_phantom_price():
    old = parse_targets_list("91k@50 93k@50".replace("@", " @ ").split())
    assert D("50") in [x["price"] for x in old]  # the bug this replaces: a target priced at 50
    assert D("50") not in [x["price"] for x in parse_targets_list(norm("91k@50 93k@50"))]


def test_plain_prices_still_default_last_to_100():
    assert _parse("91k 93k") == [(D("91000"), 0.0), (D("93000"), 100.0)]


def test_unequal_split_and_decimals():
    assert _parse("0.0123@30 0.0130@70") == [(D("0.0123"), 30.0), (D("0.0130"), 70.0)]


@pytest.mark.parametrize("bad", ["", "   ", "@", "%"])
def test_garbage_gives_no_targets_not_phantoms(bad):
    assert parse_targets_list(norm(bad)) == []
