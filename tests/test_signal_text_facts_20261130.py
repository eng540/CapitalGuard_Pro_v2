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


def test_commas_separate_numbers_unless_they_are_thousands_separators():
    assert [t["literal"] for t in f.price_tokens("TP: 3100,3200,3300")] == [D(3100), D(3200), D(3300)]
    assert [t["literal"] for t in f.price_tokens("entry 96,000 stop 98,500")] == [D(96000), D(98500)]
    assert [t["literal"] for t in f.price_tokens("TP1 3100, TP2 3200")] == [D(3100), D(3200)]


@pytest.mark.parametrize("text", ["Entry 2024-11-30", "entry 30-11-2024 stop 5", "entry 11/30/2024", "entry 5 - 50000"])
def test_dates_and_wild_ratios_are_not_zones(text):
    assert f.entry_zone(text) is None


def test_close_stop_needs_a_stop_word_before_it():
    assert f.close_stop("stop 59000 and closes above 60000 for target") is None
    assert f.close_stop("BTC closes above 78K") is None
    assert f.close_stop("stop: daily close above 3100")["price"] == D(3100)
    assert f.close_stop("وقف الخسارة إغلاق يومي تحت 0.00975")["direction"] == "BELOW"


def test_scale_check_against_the_entry():
    assert f.rescale_to_entry(96000, 95) == (D(95000), True)
    assert f.rescale_to_entry(96000, 95000) == (95000, False)
    assert f.rescale_to_entry(96000, 5) == (5, False)        # x1000 = 5000: not near 96000
    assert f.rescale_to_entry(0.0111, 0.0105) == (0.0105, False)


def test_fix_units_on_the_real_btc_post_expands_stop_and_targets_from_the_text_only():
    text = "Short #BTC مناطق الدخول 96000-96500 ايقاف خسارة 98K الاهداف 95 94 93 90 85"
    data = {"entry": 96000, "stop_loss": 98, "targets": [{"price": p, "close_percent": 20} for p in (95, 94, 93, 90, 85)]}
    out, notes = f.fix_units(text, data)
    assert out["stop_loss"] == D(98000) and [t["price"] for t in out["targets"]] == [D(p * 1000) for p in (95, 94, 93, 90, 85)]
    assert {n["basis"] for n in notes} == {"UNIT_TOKEN", "SCALE_VS_ENTRY"}
    # a number the text does not contain is never rescaled
    out, notes = f.fix_units("entry 96000 stop 98000 target 100", {"entry": 96000, "stop_loss": 98000, "targets": [{"price": 77, "close_percent": 100}]})
    assert out["targets"][0]["price"] == 77 and notes == []
    # nothing to fix: untouched
    d2 = {"entry": 96000, "stop_loss": 98000, "targets": [{"price": 95000, "close_percent": 100}]}
    assert f.fix_units("entry 96000 stop 98000 tp 95000", d2) == (d2, [])


def test_routing_applies_the_unit_fix_only_when_the_flag_is_on(monkeypatch):
    import asyncio
    from capitalguard.application.services import historical_ai_routing as r
    from types import SimpleNamespace

    text = "Short #BTC entry 96000-96500 stop 98K targets 95 94 93"
    ai = {"status": "success", "data": {"asset": "BTCUSDT", "side": "SHORT", "entry": 96000, "stop_loss": 98,
                                          "targets": [{"price": p, "close_percent": 33.3} for p in (95, 94, 93)]}}

    async def call(t):
        return ai

    local = SimpleNamespace(parse_status="UNPARSED", data={}, parser_path="x")
    monkeypatch.delenv("HISTORICAL_UNIT_EXPANSION", raising=False)
    off = asyncio.run(r.route_text_ai_first(local, text, call))
    assert off.outcome != r.AI_PARSED or off.data["targets"][0]["price"] == D(95)
    monkeypatch.setenv("HISTORICAL_UNIT_EXPANSION", "on")
    on = asyncio.run(r.route_text_ai_first(local, text, call))
    assert on.outcome == r.AI_PARSED and on.data["stop_loss"] == D(98000) and on.data["targets"][0]["price"] == D(95000)
    assert on.data["unit_fix"]


@pytest.mark.parametrize("text,data", [
    ("BTC long entry 96000 sl 2.5% tp 100 lev 100x", {"entry": 96000, "stop_loss": 2.5, "targets": [{"price": 100, "close_percent": 100}]}),
    ("entry 96000 tp 100x", {"entry": 96000, "targets": [{"price": 100, "close_percent": 100}]}),
    ("entry 96000 leverage 50 tp 95000", {"entry": 96000, "stop_loss": 50}),
    ("entry 0.5 tp 0.0004", {"entry": 0.5, "targets": [{"price": 0.0004, "close_percent": 100}]}),
    ("entry 96000 sl 5 pips", {"entry": 96000, "stop_loss": 5}),
])
def test_unit_fix_leaves_percent_leverage_pips_and_low_priced_decimals_alone(text, data):
    out, notes = f.fix_units(text, data)
    assert out == data and notes == []


def test_unit_fix_output_is_a_plain_decimal():
    out, _ = f.fix_units("Short entry 96000 stop 98.5K targets 95", {"entry": 96000, "stop_loss": 98.5, "targets": [{"price": 95, "close_percent": 100}]})
    assert out["stop_loss"] == D(98500) and isinstance(out["stop_loss"], D) and str(out["stop_loss"]) == "98500"
    assert str(out["targets"][0]["price"]) == "95000"


@pytest.mark.parametrize("text,data", [
    ("entry 96000 sl 3 percent", {"entry": 96000, "stop_loss": 3}),
    ("entry 96000 sl 3 بالمئة", {"entry": 96000, "stop_loss": 3}),
    ("entry 96000 sl 3٪", {"entry": 96000, "stop_loss": 3}),
    ("entry 96000 leverage: 100", {"entry": 96000, "stop_loss": 100}),
    ("entry 96000 lev=100", {"entry": 96000, "stop_loss": 100}),
    ("entry 96000 الرافعة : 100", {"entry": 96000, "stop_loss": 100}),
    ("entry 96000 رافعة 100", {"entry": 96000, "stop_loss": 100}),
])
def test_unit_fix_percent_words_and_leverage_labels_are_guarded(text, data):
    out, notes = f.fix_units(text, data)
    assert out == data and notes == []


def test_unit_fix_never_expands_a_list_partially():
    data = {"entry": 3000, "targets": [{"price": 3, "close_percent": 50}, {"price": 3.1, "close_percent": 50}]}
    out, notes = f.fix_units("entry 3000 tp 3 3.1", data)
    assert out["targets"] == data["targets"] and notes == []
    full = {"entry": 3000, "targets": [{"price": 3, "close_percent": 50}, {"price": 4, "close_percent": 50}]}
    out, notes = f.fix_units("entry 3000 tp 3 4", full)
    assert [t["price"] for t in out["targets"]] == [D(3000), D(4000)] and len(notes) == 2


@pytest.mark.parametrize("text", ["entry 96000 leverage up to 100", "entry 96000 lev. 100", "entry 96000 leverage up to 20 stop 5"])
def test_leverage_phrases_with_filler_words_are_guarded(text):
    data = {"entry": 96000, "stop_loss": 100 if "100" in text else 5}
    out, notes = f.fix_units(text, data)
    assert out == data and notes == []


def test_partial_scale_guess_is_dropped_but_explicit_k_is_kept():
    out, notes = f.fix_units("entry 3000 tp 3k 3200", {"entry": 3000, "targets": [{"price": 3, "close_percent": 50}, {"price": 3200, "close_percent": 50}]})
    assert [t["price"] for t in out["targets"]] == [D(3000), 3200] and [n["basis"] for n in notes] == ["UNIT_TOKEN"]
    out, notes = f.fix_units("entry 3000 tp 3k 3.1", {"entry": 3000, "targets": [{"price": 3, "close_percent": 50}, {"price": 3.1, "close_percent": 50}]})
    assert out["targets"][0]["price"] == D(3000) and out["targets"][1]["price"] == 3.1
