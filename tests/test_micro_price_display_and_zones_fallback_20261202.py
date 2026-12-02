from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from types import SimpleNamespace

from capitalguard.application.services.historical_forwarding_service import HistoricalForwardingService
from capitalguard.application.services.replay_measurement import Levels, measure

T = datetime(2026, 12, 2, 14, 40, tzinfo=timezone.utc)


def ev(kind, minutes, price):
    return {"type": kind, "timestamp": T + timedelta(minutes=minutes), "price": price}


def test_micro_prices_keep_their_digits_in_the_measurement():
    lv = Levels("SHORT", D("0.0000036"), D("0.0000038"), (D("0.00000325"), D("0.0000034")), (D("0.5"), D("0.5")))
    m = measure(lv, [ev("ACTIVATED", 0, "0.0000036"), ev("TP1", 5, "0.00000325")])
    assert m["entry_planned"] == "0.0000036" and m["stop"] == "0.0000038" and m["entry_price"] == "0.0000036"
    assert [t["level"] for t in m["targets"]] == ["0.00000325", "0.0000034"]
    assert "0.0000036" in {p["price"] for p in m["timeline"] if p.get("price")}


def test_ordinary_prices_keep_the_two_decimal_form():
    lv = Levels("LONG", D(100), D(90), (D(110), D(120)), (D("0.5"), D("0.5")))
    m = measure(lv, [ev("ACTIVATED", 0, "100"), ev("TP1", 10, "110")])
    assert m["entry_planned"] == "100.00" and m["stop"] == "90.00" and m["targets"][0]["level"] == "110.00"
    assert m["pnl_pct"].endswith(".00") or "." in m["pnl_pct"]


def C(i, o, h, l, c):
    return SimpleNamespace(open_time=T + timedelta(minutes=i), open=o, high=h, low=l, close=c)


class FuturesFailsProvider:
    def __init__(self):
        self.markets = []

    def fetch_with_coverage(self, **kw):
        self.markets.append(kw["market"])
        if kw["market"] == "FUTURES":
            raise RuntimeError("HTTP 400")
        cs = [C(0, 70600, 70650, 70550, 70600), C(1, 70600, 70620, 69900, 70000), C(2, 70000, 71100, 69950, 71000)]
        return cs, "ep", SimpleNamespace(status=SimpleNamespace(value="FULL"))


def _svc():
    svc = HistoricalForwardingService.__new__(HistoricalForwardingService)
    svc.replay_service = SimpleNamespace(_provider_symbol=lambda s: "BTCUSDT", _fetch_market=lambda s: "FUTURES")
    return svc


MD = {"semantic_projection": {"canonical": {"entry": "70000", "stop_loss": "69500", "entry_high": "70300"}}}


def _sig(market):
    return SimpleNamespace(entry="70000", stop_loss="69500", side="LONG", market=market, targets=[{"price": "71000", "close_percent": 100}], decision_timestamp=T)


def test_zones_fall_back_to_spot_when_futures_cannot_serve_an_unstated_market():
    p = FuturesFailsProvider()
    item = {}
    _svc()._attach_zones(item, SimpleNamespace(metadata_json=MD), _sig(None), {}, p, T + timedelta(hours=2), 3)
    assert item["zones"]["status"] == "OK" and p.markets == ["FUTURES", "SPOT"]


def test_zones_do_not_switch_series_when_the_market_was_stated():
    p = FuturesFailsProvider()
    item = {}
    _svc()._attach_zones(item, SimpleNamespace(metadata_json=MD), _sig("FUTURES"), {}, p, T + timedelta(hours=2), 3)
    assert item["zones"]["status"] == "UNAVAILABLE" and p.markets == ["FUTURES"]
