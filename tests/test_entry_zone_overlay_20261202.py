from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from capitalguard.application.services.entry_zone_overlay import choose_interval, compute_overlay, entry_high_from_metadata

T0 = datetime(2026, 3, 1, 12, 0, tzinfo=timezone.utc)


def C(i, o, h, l, c):
    return SimpleNamespace(open_time=T0 + timedelta(minutes=i), open=o, high=h, low=l, close=c)


class P:
    def __init__(self, candles=None, boom=False):
        self.candles, self.boom, self.calls = candles or [], boom, []

    def fetch_with_coverage(self, **kw):
        self.calls.append(kw)
        if self.boom:
            raise RuntimeError("x")
        return self.candles, "ep", SimpleNamespace(status=SimpleNamespace(value="FULL"))


KW = dict(asset="BTCUSDT", market="FUTURES", side="LONG", entry="70000", entry_high="70300", stop_loss="69500",
          targets=[{"price": "71000", "close_percent": 100}], decision_time=T0, end_time=T0 + timedelta(hours=3),
          now=T0 + timedelta(days=1))


def test_interval_ladder_caps_pages():
    assert choose_interval(T0, T0 + timedelta(days=3)) == "1m"
    assert choose_interval(T0, T0 + timedelta(days=20)) == "5m"
    assert choose_interval(T0, T0 + timedelta(days=300)) == "1h"
    assert choose_interval(T0, T0 + timedelta(days=2000)) == "1d"


def test_overlay_runs_one_provider_call_and_reports_baselines():
    p = P([C(0, 70600, 70650, 70550, 70600), C(1, 70600, 70620, 69900, 70000), C(2, 70000, 71100, 69950, 71000)])
    r = compute_overlay(p, **KW)
    assert len(p.calls) == 1 and r["status"] == "OK" and r["zones_filled"] == 3 and r["interval"] == "1m"
    assert set(r["baselines"]) == {"UPPER", "MIDDLE", "LOWER"}


def test_no_range_gives_none_and_no_call():
    p = P()
    assert compute_overlay(p, **{**KW, "entry_high": None}) is None and p.calls == []


def test_provider_error_is_contained():
    assert compute_overlay(P(boom=True), **KW) == {"status": "UNAVAILABLE"}


def test_window_end_is_clamped_to_now():
    p = P([C(0, 70600, 70650, 70550, 70600)])
    compute_overlay(p, **{**KW, "end_time": T0 + timedelta(days=30), "now": T0 + timedelta(hours=2)})
    assert p.calls[0]["end"] == T0 + timedelta(hours=2)


def test_entry_high_needs_same_entry_and_stop():
    md = {"semantic_projection": {"canonical": {"entry": "70000", "stop_loss": "69500", "entry_high": "70300"}}}
    assert entry_high_from_metadata(md, "70000.00", "69500") == "70300"
    assert entry_high_from_metadata(md, "70100", "69500") is None
    assert entry_high_from_metadata({}, "1", "2") is None


def test_engine_candles_reused_without_a_fetch():
    p = P()
    cs = [C(0, 70600, 70650, 70550, 70600), C(1, 70600, 70620, 69900, 70000), C(2, 70000, 71100, 69950, 71000)]
    r = compute_overlay(p, **KW, candles=cs)
    assert p.calls == [] and r["interval"] == "1m" and r["zones_filled"] == 3 and r["r_multiple"] is not None


def test_coarse_resolution_or_partial_coverage_withholds_r():
    cs = [C(0, 70600, 70650, 70550, 70600), C(1, 70600, 70620, 69900, 70000), C(2, 70000, 71100, 69950, 71000)]

    class Q(P):
        def fetch_with_coverage(self, **kw):
            return cs, "ep", SimpleNamespace(status=SimpleNamespace(value="PARTIAL_WINDOW"))
    r = compute_overlay(Q(), **KW)
    assert r["approximate"] is True and r["r_multiple"] is None and r["zones_filled"] == 3
    assert all(v["r_multiple"] is None for v in r["baselines"].values())
    long_kw = {**KW, "end_time": T0 + timedelta(days=300), "now": T0 + timedelta(days=301)}
    r2 = compute_overlay(P(cs), **long_kw)
    assert r2["interval"] == "1h" and r2["approximate"] is True and r2["r_multiple"] is None


def test_kept_candles_noncontiguous_or_late_start_are_handled():
    gap = [C(0, 70600, 70650, 70550, 70600), C(1, 70600, 70620, 69900, 70000), C(5, 70000, 71100, 69950, 71000)]
    assert compute_overlay(P(), **KW, candles=gap) == {"status": "NEEDS_FETCH"}
    late = [C(10, 70600, 70650, 70550, 70600), C(11, 70600, 70620, 69900, 70000), C(12, 70000, 71100, 69950, 71000)]
    r = compute_overlay(P(), **KW, candles=late)
    assert r["approximate"] is True and r["r_multiple"] is None


def test_kept_candles_coarse_step_is_approximate_and_trimmed_to_window():
    h = [SimpleNamespace(open_time=T0 + timedelta(hours=i), open=70600, high=70650, low=70550, close=70600) for i in range(6)]
    r = compute_overlay(P(), **{**KW, "end_time": T0 + timedelta(hours=3)}, candles=h)
    assert r["interval"] == "1h" and r["approximate"] is True and r["r_multiple"] is None


def test_real_provider_class_accepts_and_enforces_max_pages():
    from capitalguard.infrastructure.market.historical_ohlcv_provider import BinanceHistoricalOhlcvProvider

    class Client:
        def __init__(self):
            self.calls = 0

        def get_historical_ohlcv(self, *, symbol, interval, start, end, market, limit):
            self.calls += 1
            return [SimpleNamespace(symbol=symbol, market=market, open_time=start + timedelta(minutes=i), open=1, high=1, low=1, close=1, volume=1, provider_endpoint="e") for i in range(limit)]

    c = Client()
    prov = BinanceHistoricalOhlcvProvider(client=c, max_pages=10)
    assert prov.max_pages == 10
    prov.fetch_with_coverage(asset="BTCUSDT", market="FUTURES", interval="1m", start=T0, end=T0 + timedelta(days=30), limit=1000)
    assert c.calls == 10
