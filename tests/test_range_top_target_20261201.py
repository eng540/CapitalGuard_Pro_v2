from capitalguard.application.services.range_top_targets import drop_range_tops

FET = "FETUSDT LONG SPOT\nEntry 0.151\nTP1: 0.228\nTP2: 0.245\nTP3: 0.272\nTP4: 0.29\nTP5: 0.38\nHODL Target - $0.38 - $0.50\nSL 0.144"
P5 = ["0.228", "0.245", "0.272", "0.29", "0.38"]


def test_range_top_dropped():
    assert drop_range_tops(P5 + ["0.5"], FET) == P5


def test_real_five_untouched():
    assert drop_range_tops(P5, FET) == P5


def test_price_written_elsewhere_is_kept():
    text = FET + "\nTP6: 0.50"
    assert drop_range_tops(P5 + ["0.5"], text) == P5 + ["0.5"]


import pytest


@pytest.mark.parametrize(
    "prices,text",
    [
        (["82000", "82500", "83000"], "Targets 82000 - 82500 - 83000"),
        (["110", "120", "130", "140"], "tp 110 - 120 - 130 - 140"),
        (["82000", "82500"], "TP 82000 to 82500"),
        (["82000", "82500"], "Targets 82000 - 82500"),
        (["110", "120", "130"], "TP1 110\nTP2 120 - 130\n"),
        (["110", "120", "130"], "TP1 110 TP2 120 TP3 130 - 140 - 150"),
        (["82000", "82500", "83000"], "Targets 82000 - 82500 / 82500 - 83000"),
        (["110", "120", "130"], "TP1 110 - 120 / TP2 120 - 130"),
    ],
)
def test_dash_chains_and_plain_ranges_keep_every_target(prices, text):
    assert drop_range_tops(prices, text) == prices


def test_no_range_no_change():
    assert drop_range_tops(["110", "120"], "tp 110 120") == ["110", "120"]


def test_routing_record_final_reading_drops_the_range_top():
    from decimal import Decimal
    from capitalguard.application.services import historical_ai_routing as r
    from capitalguard.application.services import historical_ai_routing_record as rec

    prices = ["0.228", "0.245", "0.272", "0.29", "0.38", "0.5"]
    targets = [{"price": Decimal(p), "close_percent": 0.0} for p in prices]
    decision = r.RoutingDecision(r.AI_PARSED, True, "PARSED", "x", {"asset": "FETUSDT", "side": "LONG", "entry": Decimal("0.151"),
                                 "stop_loss": Decimal("0.144"), "targets": targets}, None)
    record = rec.build_routing_record(decision, raw_text=FET, local_data={})
    assert [str(t["price"]) for t in record["final_reading"]["targets"]] == prices[:5]
