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


class SeriesProvider:
    """Serves a series per market; FUTURES raises like Binance does for a micro asset (400)."""
    def __init__(self, spot_price=70600):
        self.markets = []
        self.spot_price = spot_price

    def fetch_with_coverage(self, **kw):
        self.markets.append(kw["market"])
        if kw["market"] == "FUTURES":
            raise RuntimeError("HTTP 400")
        p = self.spot_price
        cs = [C(0, p, p + 50, p - 50, p), C(1, p, p + 20, p - 700, p - 600), C(2, p - 600, p + 500, p - 650, p + 400)]
        return cs, "ep", SimpleNamespace(status=SimpleNamespace(value="FULL"))


def _svc():
    svc = HistoricalForwardingService.__new__(HistoricalForwardingService)
    svc.replay_service = SimpleNamespace(_provider_symbol=lambda s: "BTCUSDT", _fetch_market=lambda s: "FUTURES")
    return svc


MD = {"semantic_projection": {"canonical": {"entry": "70000", "stop_loss": "69500", "entry_high": "70300"}}}


def _sig(market):
    return SimpleNamespace(entry="70000", stop_loss="69500", side="LONG", market=market, targets=[{"price": "71000", "close_percent": 100}], decision_timestamp=T)


def _attach(p, market, replay):
    item = {}
    budget = _svc()._attach_zones(item, SimpleNamespace(metadata_json=MD), _sig(market), replay, p, T + timedelta(hours=2), 3)
    return item, budget


def test_zones_use_the_series_the_replay_actually_used_and_say_so():
    p = SeriesProvider()
    item, budget = _attach(p, None, {"assumed_market": "SPOT", "market_fallback": True})
    assert item["zones"]["status"] == "OK" and item["zones"]["market_used"] == "SPOT"
    assert p.markets == ["SPOT"] and budget == 2  # one fetch, inside the batch budget
    from capitalguard.interfaces.telegram.zones_card import zones_lines
    assert "سلسلة SPOT" in "\n".join(zones_lines(item["zones"]))


def test_zones_never_switch_series_without_the_replay_doing_so():
    p = SeriesProvider()
    item, _ = _attach(p, None, {})  # replay kept FUTURES (or no info): no silent switch to SPOT on an error
    assert item["zones"]["status"] == "UNAVAILABLE" and p.markets == ["FUTURES"]


def test_a_market_on_the_signal_is_never_switched_even_when_the_replay_says_spot():
    p = SeriesProvider()
    item, _ = _attach(p, "FUTURES", {"assumed_market": "SPOT"})  # inferred-from-leverage FUTURES is stored on the signal
    assert item["zones"]["status"] == "UNAVAILABLE" and p.markets == ["FUTURES"]


def test_no_spot_fetch_when_the_batch_budget_is_spent():
    p = SeriesProvider()
    item = {}
    _svc()._attach_zones(item, SimpleNamespace(metadata_json=MD), _sig(None), {"assumed_market": "SPOT"}, p, T + timedelta(hours=2), 0)
    assert item["zones"] == {"status": "UNAVAILABLE", "reason": "BUDGET"} and p.markets == []


def test_scale_guard_refuses_a_series_on_another_scale():
    p = SeriesProvider(spot_price=70)  # 1000x off the entry range
    item, _ = _attach(p, None, {"assumed_market": "SPOT"})
    assert item["zones"]["status"] == "UNAVAILABLE" and item["zones"]["reason"] == "SCALE_MISMATCH"
    from capitalguard.interfaces.telegram.zones_card import zones_lines
    assert "قد تكون سلسلة السعر بمقياس مختلف عن نطاق الدخول" in "\n".join(zones_lines(item["zones"]))


def test_card_level_pepe_measurement_keeps_every_digit():
    from capitalguard.interfaces.telegram.measurement_card import measurement_card
    lv = Levels("SHORT", D("0.0000036"), D("0.0000038"), (D("0.00000325"), D("0.0000034"), D("0.0000035")), (D("0.5"), D("0.25"), D("0.25")))
    m = measure(lv, [ev("ACTIVATED", 0, "0.0000036"), ev("TP1", 5, "0.00000325")])
    text = measurement_card(m, header="H")
    assert "0.0000036" in text and "0.00000325" in text and "0.0000034" in text and "0.00</code>" not in text
    from capitalguard.interfaces.telegram.presentation_adapter import build_single_result_card
    cand = {"asset": "PEPEUSDT", "side": "SHORT", "entry": "0.0000036", "stop_loss": "0.0000038", "targets": ["0.00000325", "0.0000034", "0.0000035"]}
    card = build_single_result_card(cand, closed_result=None, replay_result={"replay_status": "COMPLETED", "measurement": m}).text
    assert "0.00000325" in card and "0.0000036" in card and "0.00</code>" not in card


def test_a_distant_but_plausible_price_still_simulates():
    p = SeriesProvider(spot_price=94500)  # about 35% above the 70000-70300 range
    item, _ = _attach(p, None, {"assumed_market": "SPOT"})
    assert item["zones"].get("reason") != "SCALE_MISMATCH"


def test_four_x_and_a_quarter_are_mismatches():
    for price in (300000, 17000):
        item, _ = _attach(SeriesProvider(spot_price=price), None, {"assumed_market": "SPOT"})
        assert item["zones"].get("reason") == "SCALE_MISMATCH"


def test_a_candle_still_forming_gives_no_verdict_and_a_completed_one_does():
    from capitalguard.application.services.entry_zone_overlay import compute_overlay
    now = T + timedelta(seconds=90)

    class Fresh:
        def fetch_with_coverage(self, **kw):
            # minute 0 is completed at T+60s; minute 1 is still forming at now=T+90s and has a wild low
            return [C(0, 70600, 70650, 70550, 70600), C(1, 70600, 70620, 60000, 70000)], "ep", SimpleNamespace(status=SimpleNamespace(value="FULL"))

    kw = dict(asset="BTCUSDT", market="SPOT", side="LONG", entry="70000", entry_high="70300", stop_loss="69500",
              targets=[{"price": "71000", "close_percent": 100}], decision_time=T, end_time=T + timedelta(hours=1), now=now)
    z = compute_overlay(Fresh(), **kw)
    assert z["status"] == "OK" and z["zones_filled"] == 0  # the forming candle's 60000 low is ignored
    only_forming = dict(kw, now=T + timedelta(seconds=30))
    z = compute_overlay(Fresh(), **only_forming)
    assert z == {"status": "NO_DATA", "reason": "NO_COMPLETE_CANDLE", "interval": "1m"}
    from capitalguard.interfaces.telegram.zones_card import zones_lines
    assert "لا توجد شمعة مكتملة منذ وقت النشر بعد" in "\n".join(zones_lines(z))


def test_transient_zones_are_not_stored_as_final_and_a_second_pass_gets_a_verdict():
    from capitalguard.application.services.entry_zone_overlay import compute_overlay
    kw = dict(asset="BTCUSDT", market="SPOT", side="LONG", entry="70000", entry_high="70300", stop_loss="69500",
              targets=[{"price": "71000", "close_percent": 100}], decision_time=T, end_time=T + timedelta(hours=1))

    class P2:
        def fetch_with_coverage(self, **k):
            return [C(0, 70600, 70650, 70550, 70600)], "ep", SimpleNamespace(status=SimpleNamespace(value="FULL"))

    first = compute_overlay(P2(), now=T + timedelta(seconds=30), **kw)  # pass 1: no completed candle
    second = compute_overlay(P2(), now=T + timedelta(seconds=90), **kw)  # pass 2: one candle completed
    assert first["reason"] == "NO_COMPLETE_CANDLE" and second["status"] == "OK"
    svc = HistoricalForwardingService.__new__(HistoricalForwardingService)
    items = [{"receipt_id": 1, "zones": first}, {"receipt_id": 2, "zones": second}, {"receipt_id": 3}]
    stored = svc._persistable_items(items)
    assert "zones" not in stored[0] and stored[1]["zones"] is second and stored[2] == {"receipt_id": 3}
    assert items[0]["zones"] is first  # this pass's card still shows it
