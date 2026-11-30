from decimal import Decimal as D

import pytest

from capitalguard.application.services import signal_text_facts as f


@pytest.mark.parametrize("text,value,expect", [
    ("الوقف: 96 الف", 96, D(96000)),
    ("stop 78K", 78, D(78000)),
    ("stop 78k", 78, D(78000)),
    ("الهدف 52K", 52, D(52000)),
    ("منطقة 89-93K", 93, D(93000)),
    ("منطقة 89-93 الف", 89, D(89000)),
])
def test_unit_values_the_ai_leaves_unexpanded_are_expanded_from_the_text(text, value, expect):
    v, span = f.expand_value(text, value)
    assert v == expect and span is not None


@pytest.mark.parametrize("text,value", [
    ("entry 96 stop 98", 96),          # bare number, no unit
    ("stop 96K and entry 96", 96),     # a bare token with the same literal exists: do not guess
    ("entry 0.0111", D("0.0111")),
    ("target 5000", 5000),
])
def test_no_unit_no_expansion(text, value):
    v, span = f.expand_value(text, value)
    assert v == value and span is None


def test_unit_is_not_confused_with_words():
    assert f.price_tokens("96 kg")[0]["unit"] is False and f.price_tokens("stop 96 کلمه")[0]["unit"] is False


def test_zone_is_returned_as_low_and_high_never_collapsed():
    z = f.entry_zone("BTC short entry 96000-96500 stop 98K")
    assert (z["low"], z["high"]) == (D(96000), D(96500))
    z = f.entry_zone("دخول: 0.0111 - 0.01050 وقف تحت")
    assert (z["low"], z["high"]) == (D("0.0105"), D("0.0111"))
    z = f.entry_zone("zone entry 89-93K stop 96K")
    assert (z["low"], z["high"]) == (D(89000), D(93000))
    z = f.entry_zone("entry 2923 to 3188 stop 3200")
    assert (z["low"], z["high"]) == (D(2923), D(3188))


def test_single_entry_and_range_outside_entry_are_not_a_zone():
    assert f.entry_zone("entry 96000 stop 98000") is None
    assert f.entry_zone("entry 96000 targets 95000-94000") is None
    assert f.entry_zone("stop 98-99K") is None


@pytest.mark.parametrize("text,tf,d,price", [
    ("stop on a daily close above 3100", "DAILY", "ABOVE", D(3100)),
    ("fails on weekly close above 78K", "WEEKLY", "ABOVE", D(78000)),
    ("وقف الخسارة: إغلاق يومي تحت 0.00975", "DAILY", "BELOW", D("0.00975")),
    ("الوقف اغلاق شهري فوق 3200", "MONTHLY", "ABOVE", D(3200)),
    ("stop: close below 59000", "UNSPECIFIED", "BELOW", D(59000)),
])
def test_close_conditioned_stop(text, tf, d, price):
    c = f.close_stop(text)
    assert (c["timeframe"], c["direction"], c["price"]) == (tf, d, price)


def test_plain_stop_is_not_a_close_stop():
    assert f.close_stop("stop 98000 target 95000") is None
