from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from capitalguard.application.services.historical_forwarding_service import HistoricalForwardingService
from capitalguard.interfaces.telegram.zones_card import zones_lines

T0 = datetime(2026, 3, 1, 12, 0, tzinfo=timezone.utc)


def C(i, o, h, l, c):
    return SimpleNamespace(open_time=T0 + timedelta(minutes=i), open=o, high=h, low=l, close=c)


class P:
    def fetch_with_coverage(self, **kw):
        cs = [C(0, 70600, 70650, 70550, 70600), C(1, 70600, 70620, 69900, 70000), C(2, 70000, 71100, 69950, 71000)]
        return cs, "ep", SimpleNamespace(status=SimpleNamespace(value="FULL"))


def _svc():
    svc = HistoricalForwardingService.__new__(HistoricalForwardingService)
    svc.replay_service = SimpleNamespace(_provider_symbol=lambda s: "BTCUSDT", _fetch_market=lambda s: "FUTURES")
    return svc


SIG = SimpleNamespace(entry="70000", stop_loss="69500", side="LONG", targets=[{"price": "71000", "close_percent": 100}], decision_timestamp=T0)
MD = {"semantic_projection": {"canonical": {"entry": "70000", "stop_loss": "69500", "entry_high": "70300"}}}


def test_attach_adds_zones_for_a_ranged_post():
    item = {}
    _svc()._attach_zones(item, SimpleNamespace(metadata_json=MD), SIG, {"run": SimpleNamespace(exit_timestamp=T0 + timedelta(hours=1))}, P(), T0 + timedelta(hours=2), 3)
    z = item["zones"]
    # 20261204: independent levels (owner 57319353), no equal-weight zones and no blended result
    # 20261205: the zone is ONE order at the first touched edge (owner 62228736, D27)
    assert z["mode"] == "EDGE_ORDER" and z["zones_total"] == 1 and "baselines" not in z


def test_attach_skips_a_post_without_a_range_and_never_raises():
    item = {}
    assert _svc()._attach_zones(item, SimpleNamespace(metadata_json={}), SIG, {}, P(), T0, 3) == 3
    assert item == {}
    _svc()._attach_zones(item, None, None, None, None, None, 3)
    assert item == {}


def test_card_lines_label_the_model_and_show_counts():
    item = {}
    _svc()._attach_zones(item, SimpleNamespace(metadata_json=MD), SIG, {}, P(), T0 + timedelta(hours=2), 3)
    text = "\n".join(zones_lines(item["zones"]))
    assert "المنطقة أمر واحد" in text and "مستقلة" not in text and "متساوية" not in text and "ثلاث مناطق" not in text


def test_card_lines_not_entered_and_unavailable():
    assert "لم يدخل من أي منطقة" in "\n".join(zones_lines({"status": "OK", "zones_filled": 0, "zones": []}))
    assert "تعذّر" in "\n".join(zones_lines({"status": "UNAVAILABLE"}))
    assert zones_lines(None) == [] and zones_lines({"status": "WEIRD"}) == []


def test_budget_is_spent_one_per_fetch_and_exhausted_budget_says_unavailable():
    item = {}
    left = _svc()._attach_zones(item, SimpleNamespace(metadata_json=MD), SIG, {}, P(), T0 + timedelta(hours=2), 1)
    assert left == 0 and item["zones"]["status"] == "OK"
    item2 = {}
    assert _svc()._attach_zones(item2, SimpleNamespace(metadata_json=MD), SIG, {}, P(), T0 + timedelta(hours=2), 0) == 0
    assert item2["zones"] == {"status": "UNAVAILABLE", "reason": "BUDGET"}
    assert "حد الجلب" in "\n".join(zones_lines(item2["zones"]))


def test_kept_candles_cost_no_budget():
    item = {}
    cs = [C(0, 70600, 70650, 70550, 70600), C(1, 70600, 70620, 69900, 70000)]
    assert _svc()._attach_zones(item, SimpleNamespace(metadata_json=MD), SIG, {"measurement_candles": cs}, None, T0 + timedelta(hours=2), 2) == 2
    assert item["zones"]["interval"] == "1m"


def test_card_lines_unstated_split_unusable_and_approximate():
    base = {"status": "OK", "zones_filled": 1, "zones": [], "average_entry": "70300", "state": "ACTIVE", "baselines": {}}
    assert "غير منصوصة" in "\n".join(zones_lines({**base, "r_multiple": None, "split_stated": False}))
    assert "تقريبية" in "\n".join(zones_lines({**base, "r_multiple": None, "approximate": True, "split_stated": True}))
    assert "هدف داخل نطاق الدخول" in "\n".join(zones_lines({"status": "UNUSABLE", "reason": "target_inside_range"}))


def test_noncontiguous_kept_candles_fall_back_to_the_budgeted_fetch():
    item = {}
    gap = [C(0, 70600, 70650, 70550, 70600), C(1, 70600, 70620, 70200, 70300), C(5, 70300, 70320, 69900, 70000)]
    left = _svc()._attach_zones(item, SimpleNamespace(metadata_json=MD), SIG, {"measurement_candles": gap}, P(), T0 + timedelta(hours=2), 2)
    assert left == 1 and item["zones"]["status"] == "OK"


def test_card_shows_realized_and_open_part_and_missed():
    base = {"status": "OK", "zones_filled": 1, "zones": [], "average_entry": "70300", "state": "ACTIVE", "baselines": {}, "split_stated": True}
    t = "\n".join(zones_lines({**base, "r_multiple": None, "realized_r": "0.0000", "open_fraction": "0.3333"}))
    assert "جزء مفتوح 33%" in t
    assert "فاتت" in "\n".join(zones_lines({**base, "zones_filled": 0, "state": "MISSED"}))
    assert "الوقف يغلب" in "\n".join(zones_lines({**base, "zones_filled": 0, "state": "NOT_ENTERED", "gap_through_stop_no_entry": True}))
