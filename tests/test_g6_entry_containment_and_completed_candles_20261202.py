"""G6 entry truth rules: a fill needs the candle range to contain the entry price, and only completed candles decide.

Covers LONG and SHORT, both boundary edges (inclusive), the never-touched cases on both sides, and the forming-candle
exclusion (a candle whose close is after the fetch time carries a partial high/low and must not decide).
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from capitalguard.application.services.historical_market_replay_service import HistoricalMarketReplayService, MarketCandle
from capitalguard.application.services.historical_signal_service import HistoricalSignalService


def _t(h, m=0):
    return datetime(2026, 10, 20, h, m, tzinfo=timezone.utc)


def _candle(t, o, h, l, c):
    return MarketCandle("BTCUSDT", "Futures", t, Decimal(str(o)), Decimal(str(h)), Decimal(str(l)), Decimal(str(c)), Decimal("1"), "g6-truth-test")


def _run(db_session, side, posted, entry, stop, targets, candles, fetched_at=None):
    svc = HistoricalSignalService()
    ev = svc.ingest_evidence(db_session, source_kind="AUTHORIZED_USER_HISTORY", message_timestamp=posted, raw_text="g6-truth")
    sig = svc.create_signal(
        db_session, evidence_id=ev.id, decision_timestamp=posted, analyst_id=1, asset="BTCUSDT", side=side,
        entry=Decimal(str(entry)), stop_loss=Decimal(str(stop)),
        targets=[{"price": str(p), "close_percent": 0} for p in targets],
    )
    events = HistoricalMarketReplayService().replay_candles(
        db_session, signal_id=sig.id, replay_end=_t(23, 59), candles=candles, fetched_at=fetched_at)
    return [e.event_type for e in events]


def test_long_entry_inside_range_activates(db_session):
    candles = [_candle(_t(13, 1), 81600, 81650, 81490, 81600)]
    assert _run(db_session, "LONG", _t(13), 81500, 81000, [82000], candles) == ["ACTIVATED"]


def test_long_entry_below_range_never_fills(db_session):
    candles = [_candle(_t(13, 1), 81600, 81650, 81490, 81600)]
    assert _run(db_session, "LONG", _t(13), 80000, 79500, [82000], candles) == []


def test_long_entry_above_market_is_immediate_execution_when_enabled(db_session, monkeypatch):
    import capitalguard.application.services.entry_zones as m
    monkeypatch.setattr(m, 'IMMEDIATE_EXECUTION_ENABLED', True)
    # Owner rule (47849975): a buy entry at or above the decision price executes at once, at the decision candle open.
    candles = [_candle(_t(13, 1), 81600, 81650, 81490, 81600)]
    assert _run(db_session, "LONG", _t(13), 82000, 79500, [83000], candles) == ["ACTIVATED"]


def test_short_entry_inside_range_activates(db_session):
    candles = [_candle(_t(13, 1), 81600, 81650, 81490, 81600)]
    assert _run(db_session, "SHORT", _t(13), 81600, 82000, [81000], candles) == ["ACTIVATED"]


def test_short_entry_above_range_never_fills(db_session):
    # The PEPE case: the candle trades entirely below a SHORT sell limit; no fill, no target.
    candles = [_candle(_t(13, 1), 81500, 81550, 81400, 81450)]
    assert _run(db_session, "SHORT", _t(13), 81600, 82000, [81400], candles) == []


def test_short_entry_below_market_is_immediate_execution_when_enabled(db_session, monkeypatch):
    import capitalguard.application.services.entry_zones as m
    monkeypatch.setattr(m, 'IMMEDIATE_EXECUTION_ENABLED', True)
    candles = [_candle(_t(13, 1), 81500, 81550, 81400, 81450)]
    assert _run(db_session, "SHORT", _t(13), 81000, 82000, [80500], candles) == ["ACTIVATED"]


def test_long_entry_at_low_edge_fills(db_session):
    candles = [_candle(_t(13, 1), 81600, 81650, 81500, 81600)]
    assert _run(db_session, "LONG", _t(13), 81500, 81000, [82000], candles) == ["ACTIVATED"]


def test_short_entry_at_high_edge_fills(db_session):
    candles = [_candle(_t(13, 1), 81500, 81600, 81400, 81500)]
    assert _run(db_session, "SHORT", _t(13), 81600, 82000, [81000], candles) == ["ACTIVATED"]


def test_forming_candle_decides_nothing(db_session):
    # interval defaults to 1m; the 13:01 candle's close (13:02) is after the fetch time, so it is still forming.
    forming = _candle(_t(13, 1), 81600, 81650, 81490, 81600)
    fetched_at = _t(13, 1) + timedelta(seconds=30)
    assert _run(db_session, "LONG", _t(13), 81500, 81000, [82000], [forming], fetched_at=fetched_at) == []


def test_completed_candle_still_decides(db_session):
    completed = _candle(_t(13, 1), 81600, 81650, 81490, 81600)
    fetched_at = _t(13, 5)
    assert _run(db_session, "LONG", _t(13), 81500, 81000, [82000], [completed], fetched_at=fetched_at) == ["ACTIVATED"]


def test_forming_candle_after_completed_ones_is_ignored(db_session):
    completed = _candle(_t(13, 1), 81600, 81650, 81490, 81600)   # contains the entry
    forming = _candle(_t(13, 5), 99999, 99999, 100, 50000)       # absurd partial range; close 13:06 > fetch 13:05:30
    fetched_at = _t(13, 5) + timedelta(seconds=30)
    types = _run(db_session, "LONG", _t(13), 81550, 81000, [82000], [completed, forming], fetched_at=fetched_at)
    assert types == ["ACTIVATED"], types


def _events(db_session, side, posted, entry, stop, targets, candles, fetched_at=None, initial_state=None):
    svc = HistoricalSignalService()
    ev = svc.ingest_evidence(db_session, source_kind="AUTHORIZED_USER_HISTORY", message_timestamp=posted, raw_text="g6-truth2")
    sig = svc.create_signal(
        db_session, evidence_id=ev.id, decision_timestamp=posted, analyst_id=1, asset="BTCUSDT", side=side,
        entry=Decimal(str(entry)), stop_loss=Decimal(str(stop)),
        targets=[{"price": str(p), "close_percent": 0} for p in targets],
    )
    return HistoricalMarketReplayService().replay_candles(
        db_session, signal_id=sig.id, replay_end=_t(23, 59), candles=candles, fetched_at=fetched_at, initial_state=initial_state)


def test_gap_through_a_long_entry_fills_at_the_open(db_session):
    # Buy limit 81000 below the market 81600. The next candle gaps entirely below it (open 80500, high 80900): the
    # range never contains 81000, but price crossed it, so the owner rule fills at the open (GAP_OPEN).
    candles = [_candle(_t(13, 0), 81600, 81650, 81500, 81550), _candle(_t(13, 1), 80500, 80900, 80400, 80600)]
    ev = _events(db_session, "LONG", _t(13), 81000, 79000, [83000], candles)
    assert [e.event_type for e in ev] == ["ACTIVATED"]
    assert ev[0].event_data["fill_kind"] == "GAP_OPEN" and ev[0].event_data["fill_price"] == "80500"


def test_gap_through_a_short_entry_fills_at_the_open(db_session):
    candles = [_candle(_t(13, 0), 81600, 81650, 81500, 81550), _candle(_t(13, 1), 82500, 82700, 82400, 82600)]
    ev = _events(db_session, "SHORT", _t(13), 82000, 83500, [80000], candles)
    assert ev[0].event_data["fill_kind"] == "GAP_OPEN" and ev[0].event_data["fill_price"] == "82500"


def test_touch_fill_kind_and_immediate_kind(db_session, monkeypatch):
    import capitalguard.application.services.entry_zones as m
    monkeypatch.setattr(m, 'IMMEDIATE_EXECUTION_ENABLED', True)
    ev = _events(db_session, "LONG", _t(13), 81500, 81000, [83000], [_candle(_t(13, 0), 81600, 81650, 81490, 81600)])
    assert ev[0].event_data["fill_kind"] == "TOUCH"
    ev = _events(db_session, "LONG", _t(13), 81600, 81000, [83000], [_candle(_t(13, 0), 81600, 81650, 81490, 81600)])
    assert ev[0].event_data["fill_kind"] == "IMMEDIATE" and ev[0].event_data["fill_price"] == "81600"  # equal = fill


def test_never_reached_from_market_side_fills_nothing_even_across_candles(db_session):
    candles = [_candle(_t(13, 0), 81600, 81650, 81500, 81550), _candle(_t(13, 1), 81550, 81700, 81520, 81650)]
    assert _events(db_session, "LONG", _t(13), 81000, 79000, [83000], candles) == []


def test_two_rounds_resume_keeps_the_excluded_forming_candle(db_session):
    # Round 1: the candle that touches the entry is still forming (fetched mid-candle), so nothing fires.
    first = _candle(_t(13, 0), 81600, 81650, 81500, 81550)
    touch = _candle(_t(13, 1), 81550, 81560, 80950, 81000)
    svc = HistoricalSignalService()
    ev = svc.ingest_evidence(db_session, source_kind="AUTHORIZED_USER_HISTORY", message_timestamp=_t(13), raw_text="g6-resume")
    sig = svc.create_signal(db_session, evidence_id=ev.id, decision_timestamp=_t(13), analyst_id=1, asset="BTCUSDT", side="LONG",
                            entry=Decimal("81000"), stop_loss=Decimal("79000"), targets=[{"price": "83000", "close_percent": 0}])
    from capitalguard.application.services.adaptive_historical_replay import LifecycleState
    r = HistoricalMarketReplayService()
    mid = _t(13, 1) + timedelta(seconds=30)
    assert r.replay_candles(db_session, signal_id=sig.id, replay_end=_t(23, 59), candles=[first, touch], fetched_at=mid) == []
    # Round 2: same candles, fetched after completion, with the reference price carried from round 1.
    state = LifecycleState(reference_price=Decimal("81600"))
    out = r.replay_candles(db_session, signal_id=sig.id, replay_end=_t(23, 59), candles=[first, touch],
                           fetched_at=_t(13, 5), initial_state=state)
    assert [e.event_type for e in out] == ["ACTIVATED"]


def test_candle_step_comes_from_open_times_not_the_label(db_session):
    # Hourly candles labelled "1m": the 13:00 candle is complete at 14:00. Fetched 13:30 it must NOT decide.
    h = [_candle(_t(13, 0), 81600, 81650, 80900, 81000)]
    svc = HistoricalSignalService()
    ev = svc.ingest_evidence(db_session, source_kind="AUTHORIZED_USER_HISTORY", message_timestamp=_t(13), raw_text="g6-step")
    sig = svc.create_signal(db_session, evidence_id=ev.id, decision_timestamp=_t(13), analyst_id=1, asset="BTCUSDT", side="LONG",
                            entry=Decimal("81000"), stop_loss=Decimal("79000"), targets=[{"price": "83000", "close_percent": 0}])
    two = h + [_candle(_t(14, 0), 81000, 81100, 80950, 81050)]
    out = HistoricalMarketReplayService().replay_candles(db_session, signal_id=sig.id, replay_end=_t(23, 59), candles=two,
                                                       interval="1m", fetched_at=_t(13, 30))
    assert out == []  # step derived = 1h, so the 13:00 candle completes at 14:00, after the fetch time


def test_stored_fetch_time_is_honoured_on_rerun(db_session):
    c = [_candle(_t(13, 0), 81600, 81650, 80900, 81000), _candle(_t(13, 1), 81000, 81050, 80950, 81000)]
    assert _run(db_session, "LONG", _t(13), 81000, 79000, [83000], c, fetched_at=_t(12, 0)) == []
    assert _run(db_session, "LONG", _t(13), 81000, 79000, [83000], c, fetched_at=_t(13, 30)) == ["ACTIVATED"]


def test_strict_mode_far_side_entry_waits_then_fills_when_price_gets_there(db_session):
    # Flag off (live): LONG 82000 above the market 81600 does not fill at once; it fills when price travels to it.
    wait = [_candle(_t(13, 0), 81600, 81650, 81500, 81550), _candle(_t(13, 1), 81550, 81700, 81520, 81650)]
    assert _events(db_session, "LONG", _t(13), 82000, 79000, [83000], wait) == []
    go = wait + [_candle(_t(13, 2), 81650, 82100, 81600, 82050)]
    ev = _events(db_session, "LONG", _t(13), 82000, 79000, [83000], go)
    assert ev[0].event_data["fill_kind"] == "TOUCH"


def test_strict_mode_gap_over_a_far_side_entry_fills_at_the_open(db_session):
    c = [_candle(_t(13, 0), 81600, 81650, 81500, 81550), _candle(_t(13, 1), 82500, 82700, 82400, 82600)]
    ev = _events(db_session, "LONG", _t(13), 82000, 79000, [84000], c)
    assert ev[0].event_data["fill_kind"] == "GAP_OPEN" and ev[0].event_data["fill_price"] == "82500"


def test_gap_through_the_stop_means_no_entry(db_session):
    # Same rule as the zones model: a candle that opens beyond the stop gives no entry, the stop wins.
    c = [_candle(_t(13, 0), 81600, 81650, 81500, 81550), _candle(_t(13, 1), 79500, 79900, 79400, 79600)]
    assert _events(db_session, "LONG", _t(13), 81000, 80000, [83000], c) == []


def test_gap_fill_event_price_is_the_fill_price(db_session):
    c = [_candle(_t(13, 0), 81600, 81650, 81500, 81550), _candle(_t(13, 1), 80500, 80900, 80400, 80600)]
    ev = _events(db_session, "LONG", _t(13), 81000, 79000, [83000], c)
    assert Decimal(str(ev[0].price)) == Decimal("80500")


def test_late_first_candle_gives_unknown_reference_and_no_immediate(db_session, monkeypatch):
    import capitalguard.application.services.entry_zones as m
    monkeypatch.setattr(m, "IMMEDIATE_EXECUTION_ENABLED", True)
    # first candle is 3 hours after the decision: it is not the decision candle, so nothing is immediate.
    c = [_candle(_t(16, 0), 81600, 81650, 81500, 81550)]
    assert _events(db_session, "LONG", _t(13), 82000, 79000, [83000], c) == []


def test_two_rounds_with_state_derived_from_round_one(db_session):
    # Round 2 takes the reference from the production helper applied to round 1's candles, not a hand-built number.
    from capitalguard.application.services.adaptive_historical_replay import LifecycleState
    r = HistoricalMarketReplayService()
    first = _candle(_t(13, 0), 100, 101, 99, 100)
    gap = _candle(_t(13, 1), 94, 94, 90, 92)  # entirely below the buy limit 95: with a lost reference there is no entry
    ref = r._first_open_after([first], _t(13))
    assert ref == Decimal("100")
    ev = _events(db_session, "LONG", _t(13), 95, 80, [110], [first, gap], initial_state=LifecycleState(reference_price=ref))
    assert ev and ev[0].event_data["fill_kind"] == "GAP_OPEN" and Decimal(str(ev[0].price)) == Decimal("94")
    assert _events(db_session, "LONG", _t(13), 95, 80, [110], [gap], initial_state=LifecycleState(reference_price=None)) == []


def test_measure_uses_the_gap_fill_price_for_pnl():
    from capitalguard.application.services.replay_measurement import Levels, measure
    lv = Levels("LONG", Decimal("81000"), Decimal("79000"), (Decimal("83000"),))
    evs = [{"type": "ACTIVATED", "timestamp": _t(13, 1), "price": Decimal("80500")}, {"type": "TP1", "timestamp": _t(14), "price": Decimal("83000")}]
    out = measure(lv, evs)
    assert Decimal(out["entry_price"]) == Decimal("80500")
    assert Decimal(out["pnl_pct"]) > Decimal("3.1")  # (83000-80500)/80500 = 3.106%, not (83000-81000)/81000 = 2.469%


def test_zones_and_replay_agree_on_far_side_entries(db_session):
    from capitalguard.application.services.entry_zones import simulate_zones
    cs = lambda *rows: [_candle(_t(13, i), *r) for i, r in enumerate(rows)]
    base = (81600, 81650, 81500, 81550)
    cases = [
        ("LONG", 82000, 79000, 84000, cs(base, (81550, 81700, 81520, 81650)), None),
        ("LONG", 82000, 79000, 84000, cs(base, (81650, 82100, 81600, 82050)), "TOUCH"),
        ("LONG", 82000, 79000, 84000, cs(base, (82500, 82700, 82400, 82600)), "GAP_OPEN"),
        ("SHORT", 81000, 83000, 79000, cs(base, (81550, 81580, 80900, 81000)), "TOUCH"),
        ("SHORT", 81000, 83000, 79000, cs(base, (80500, 80900, 80400, 80600)), "GAP_OPEN"),
        ("SHORT", 81000, 83000, 79000, cs(base, (81550, 81700, 81520, 81650)), None),
        ("LONG", 81000, 79000, 83000, cs(base, (81500, 81550, 80900, 81000)), "TOUCH"),   # ordinary limit below
    ]
    for side, entry, stop, tp, candles, want in cases:
        ev = _events(db_session, side, _t(13), entry, stop, [tp], candles)
        replay_kind = ev[0].event_data["fill_kind"] if ev and ev[0].event_type == "ACTIVATED" else None
        lv = Decimal(entry)
        z = simulate_zones(side, lv, lv, stop, [{"price": str(tp), "close_percent": 100}], candles, _t(13),
                           r_unit_override=abs(lv - Decimal(stop)), levels_override=[("UPPER", lv), ("MIDDLE", lv), ("LOWER", lv)])
        zone_kind = z["zones"][0]["kind"] if z.get("zones") and z["zones"][0]["state"] == "FILLED" else None
        assert replay_kind == want and zone_kind == want, (side, entry, want, replay_kind, zone_kind)


def _agree(db_session, side, entry, stop, tp, candles, decision):
    from capitalguard.application.services.entry_zones import simulate_zones
    ev = _events(db_session, side, decision, entry, stop, [tp], candles)
    rk = ev[0].event_data["fill_kind"] if ev and ev[0].event_type == "ACTIVATED" else None
    lv = Decimal(entry)
    z = simulate_zones(side, lv, lv, stop, [{"price": str(tp), "close_percent": 100}], candles, decision,
                       r_unit_override=abs(lv - Decimal(stop)),
                       levels_override=[("UPPER", lv), ("MIDDLE", lv), ("LOWER", lv)])
    kinds = {r["zone"]: (r["kind"] if r["state"] == "FILLED" else None) for r in z.get("zones", [])}
    return rk, kinds


def test_zones_replay_agree_equality_stop_gap_and_unknown_reference(db_session):
    base = (81600, 81650, 81500, 81550)
    mk = lambda m0, *rows: [_candle(_t(13, m0 + i), *r) for i, r in enumerate(rows)]
    # high equals a far-side LONG entry exactly: reached (>=) in both
    rk, k = _agree(db_session, "LONG", 82000, 79000, 84000, mk(0, base, (81600, 82000, 81550, 81900)), _t(13))
    assert rk == "TOUCH" and set(k.values()) == {"TOUCH"}
    # level equal to the reference counts as far in both: reached at once by the first candle (no IMMEDIATE)
    rk, k = _agree(db_session, "LONG", 81600, 79000, 84000, mk(0, base, (81550, 81580, 81500, 81560)), _t(13))
    assert rk == "TOUCH" and set(k.values()) == {"TOUCH"}
    rk, k = _agree(db_session, "SHORT", 81600, 84000, 79000, mk(0, base, (81550, 81580, 81500, 81560)), _t(13))
    assert rk == "TOUCH" and set(k.values()) == {"TOUCH"}
    # far-side LONG candle opening at or beyond the stop: no entry in both
    for o in (79000, 78900):
        rk, k = _agree(db_session, "LONG", 82000, 79000, 84000, mk(0, base, (o, 82100, 78800, 82050)), _t(13))
        assert rk is None and set(k.values()) == {None}
    # late first candle (reference unknown): both strict, never IMMEDIATE
    late = mk(10, (81600, 81700, 81500, 81650), (81650, 82100, 81600, 82050))
    rk, k = _agree(db_session, "LONG", 82000, 79000, 84000, late, _t(13))
    assert rk != "IMMEDIATE" and "IMMEDIATE" not in k.values()
    assert rk == "TOUCH" and set(k.values()) == {"TOUCH"}


def test_zones_replay_agree_each_level_of_a_range(db_session):
    from capitalguard.application.services.entry_zones import simulate_zones
    base = (81600, 81650, 81500, 81550)
    candles = [_candle(_t(13, 0), *base), _candle(_t(13, 1), 81650, 82050, 81600, 82000),
               _candle(_t(13, 2), 82600, 82700, 82500, 82650)]
    z = simulate_zones("LONG", "81800", "82400", "79000", [{"price": "84000", "close_percent": 100}], candles, _t(13))
    got = {r["zone"]: (r["kind"], r["fill_price"]) for r in z["zones"] if r["state"] == "FILLED"}
    for name, lvl in (("LOWER", 81800), ("MIDDLE", 82100), ("UPPER", 82400)):
        ev = _events(db_session, "LONG", _t(13), lvl, 79000, [84000], candles)
        rk = ev[0].event_data["fill_kind"] if ev and ev[0].event_type == "ACTIVATED" else None
        assert (got.get(name) or (None,))[0] == rk, (name, got, rk)
    assert len({k for k, _ in got.values()}) == 2  # TOUCH and GAP_OPEN both exercised


def test_replay_unknown_reference_buy_limit_fills_at_exactly_the_entry(db_session):
    late = [_candle(_t(13, 30), 94, 97, 93, 96)]
    ev = _events(db_session, "LONG", _t(13), 95, 90, [100], late)
    act = [e for e in ev if e.event_type == "ACTIVATED"]
    assert act and act[0].event_data["fill_kind"] == "TOUCH" and Decimal(str(act[0].price)) == Decimal(95)
