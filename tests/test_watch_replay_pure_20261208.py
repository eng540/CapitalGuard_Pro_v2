from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from capitalguard.application.services.historical_market_replay_service import HistoricalMarketReplayService as S, MarketCandle

T0 = datetime(2026, 11, 1, 10, 0, tzinfo=timezone.utc)
M = timedelta(minutes=1)
AGE = timedelta(days=30)


def c(i, lo, hi, base=T0):
    return MarketCandle("BTCUSDT", "FUTURES", base + i * M, D(lo), D(hi), D(lo), D(hi), D(1), "t")


def run(side, cs, pub=T0, stop="90", tp="110"):
    return S.replay_watch_candles(side, D(stop), D(tp), cs, pub, AGE)


def test_no_touch_reports_marker_after_last_candle():
    r = run("LONG", [c(0, 95, 105), c(1, 96, 104)])
    assert r["event"] is None and r["covered_until"] == T0 + 2 * M


def test_stop_long_and_short():
    assert run("LONG", [c(0, 95, 105), c(1, 89, 100)])["event"] == ("STOP_TOUCHED", D(90), T0 + M, False)
    assert run("SHORT", [c(0, 95, 99), c(1, 95, 101)], stop="100", tp="80")["event"] == ("STOP_TOUCHED", D(100), T0 + M, False)


def test_target_long_and_short():
    assert run("LONG", [c(0, 95, 111)])["event"] == ("TARGET_REACHED", D(110), T0, False)
    assert run("SHORT", [c(0, 79, 95)], stop="100", tp="80")["event"][0] == "TARGET_REACHED"


def test_stop_wins_same_candle_and_is_marked_ambiguous():
    assert run("LONG", [c(0, 89, 111)])["event"] == ("STOP_TOUCHED", D(90), T0, True)


def test_candle_holding_the_post_is_skipped():
    pub = T0 + timedelta(seconds=30)
    r = run("LONG", [c(0, 80, 120), c(1, 95, 105)], pub=pub)
    assert r["event"] is None and r["covered_until"] == T0 + 2 * M


def test_candle_opening_exactly_at_post_counts():
    assert run("LONG", [c(0, 80, 100)])["event"][0] == "STOP_TOUCHED"


def test_unsorted_input_is_ordered():
    r = run("LONG", [c(2, 89, 100), c(1, 95, 111), c(0, 95, 105)])
    assert r["event"][:1] == ("TARGET_REACHED",) and r["event"][2] == T0 + M


def test_duplicate_candle_is_not_extra_coverage():
    r = run("LONG", [c(0, 95, 105), c(0, 95, 105), c(1, 80, 120)])
    assert r["event"] is None and r["covered_until"] == T0 + M


def test_gap_stops_evidence_and_marker_is_before_gap():
    r = run("LONG", [c(0, 95, 105), c(5, 80, 120)])
    assert r["event"] is None and r["covered_until"] == T0 + M


def test_expiry_when_the_whole_candle_is_past_post_plus_age():
    base = T0 + AGE
    assert run("LONG", [c(-1, 95, 105, base)])["event"] is None                   # candle closes exactly at the limit: not yet
    assert run("LONG", [c(-1, 95, 105, base), c(0, 95, 105, base)])["event"] == ("EXPIRED", None, base, False)


def test_candle_opening_exactly_at_the_limit_expires_even_if_it_touches_the_stop():
    base = T0 + AGE
    assert run("LONG", [c(-1, 95, 105, base), c(0, 80, 120, base)])["event"][0] == "EXPIRED"   # live: every tick is past 30 days


def test_no_candles():
    assert run("LONG", []) == {"event": None, "covered_until": None}


def test_expiry_beats_stop_and_target_in_the_same_candle():
    base = T0 + AGE
    r = run("LONG", [c(0, 95, 105, base), c(1, 80, 120, base)])
    assert r["event"][0] == "EXPIRED"


def test_touch_versus_cross_edges_long_and_short():
    # a level touched EXACTLY counts; one tick short does not (same predicate as live)
    assert run("LONG", [c(0, 90, 105)])["event"][0] == "STOP_TOUCHED"
    assert run("LONG", [c(0, "90.00000001", 105)])["event"] is None
    assert run("LONG", [c(0, 95, 110)])["event"][0] == "TARGET_REACHED"
    assert run("LONG", [c(0, 95, "109.99999999")])["event"] is None
    assert run("SHORT", [c(0, 95, 100)], stop="100", tp="80")["event"][0] == "STOP_TOUCHED"
    assert run("SHORT", [c(0, 95, "99.99999999")], stop="100", tp="80")["event"] is None
    assert run("SHORT", [c(0, 80, 95)], stop="100", tp="80")["event"][0] == "TARGET_REACHED"
    assert run("SHORT", [c(0, "80.00000001", 95)], stop="100", tp="80")["event"] is None


def test_replay_uses_the_live_predicate():
    import inspect
    src = inspect.getsource(S.replay_watch_candles)
    assert "price_condition_met" in src and "_range_stop_hit" not in src
