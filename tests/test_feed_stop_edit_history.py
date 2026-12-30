"""Stop edits inside a feed gap: replay judges each tick against the stop in
force at the tick's venue trade time — never the newest committed stop, never
the pre-edit stop for post-edit ticks. Edit stamps are the ACTUAL edit time
(reviewer HOLD 2026-12-30, blocker 2): stamping the last pre-gap venue tick
hid edits made during an outage from the window check.

Mutation targets: restamping _trigger_loaded on edit, recording no history,
selecting the newest/oldest stop regardless of venue_ts, watermark stamps.
"""
import asyncio
from decimal import Decimal

import pytest

from capitalguard.application.services.alert_service import _stop_in_force
from tests.test_alert_diagnostics import KEY, _svc, _trig

pytestmark = pytest.mark.asyncio


def test_stop_edit_stamps_actual_edit_time_and_keep_ordered_history(monkeypatch):
    import capitalguard.application.services.alert_service as alerts
    svc = _svc()
    svc.active_triggers = {KEY: [_trig()]}
    # Pre-gap venue watermark far behind the actual edit moment: the
    # stamp must be the edit time, never the watermark.
    svc._symbol_last_venue_ts["ETHUSDT"] = 500_000
    clock = {"now": 1000.0}
    monkeypatch.setattr(alerts.time, "time", lambda: clock["now"])
    assert svc.apply_committed_stop("recommendation", 1, "1700")
    assert svc._stop_edits[("recommendation", 1)] == [
        (0, Decimal("1650")), (1_000_000, Decimal("1700")),
    ]
    clock["now"] = 2000.0
    assert svc.apply_committed_stop("recommendation", 1, "1660")
    assert svc._stop_edits[("recommendation", 1)] == [
        (0, Decimal("1650")), (1_000_000, Decimal("1700")), (2_000_000, Decimal("1660")),
    ]
    # The edit must NOT restamp the load record (would empty open replay horizons).
    assert ("recommendation", 1) not in svc._trigger_loaded
    # Clock goes backwards: the stamp stays non-decreasing.
    clock["now"] = 1500.0
    assert svc.apply_committed_stop("recommendation", 1, "1655")
    assert svc._stop_edits[("recommendation", 1)][-1] == (2_000_000, Decimal("1655"))


def test_stop_edit_without_any_observed_tick_falls_back_to_wall_clock():
    svc = _svc()
    svc.active_triggers = {KEY: [_trig()]}
    assert svc.apply_committed_stop("recommendation", 1, "1700")
    stamp = svc._stop_edits[("recommendation", 1)][-1][0]
    assert stamp > 1_000_000_000_000  # wall-clock ms, far above any fixture venue_ts


def test_stop_in_force_selects_by_venue_ts():
    pts = [(0, Decimal("90")), (100, Decimal("95")), (200, Decimal("100"))]
    assert _stop_in_force(pts, None) == Decimal("100")
    assert _stop_in_force(pts, 50) == Decimal("90")
    assert _stop_in_force(pts, 100) == Decimal("95")
    assert _stop_in_force(pts, 150) == Decimal("95")
    assert _stop_in_force(pts, 200) == Decimal("100")
    assert _stop_in_force(pts, 10**13) == Decimal("100")
    assert _stop_in_force([], 100) is None


async def _replay(svc, venue_ts, price):
    q = asyncio.Queue()
    q.put_nowait({
        "symbol": "ETHUSDT", "market": "Futures",
        "low": str(price), "high": str(price), "close": str(price),
        "replay": True, "venue_ts": venue_ts,
    })
    t = asyncio.ensure_future(svc._symbol_worker(KEY, q))
    await asyncio.wait_for(q.join(), 5)
    t.cancel()
    try:
        await t
    except (asyncio.CancelledError, Exception):
        pass


async def test_replay_judges_stop_in_force_at_tick_venue_ts(monkeypatch):
    """LONG entry 1668, stop 1650 edited to 1680 at actual time 1_000_000
    (during the outage; pre-gap watermark was 500_000).
    A replay tick at 1675 BEFORE the edit must not fire (1650 in force);
    the same tick AFTER the edit must fire (1680 in force)."""
    import capitalguard.application.services.alert_service as alerts
    svc = _svc()
    trig = _trig()
    trig["targets"] = [{"price": Decimal("2000"), "close_percent": 100.0}]  # keep TP out of the way
    svc.active_triggers = {KEY: [trig]}
    svc._replay_horizon_local = {KEY: {1}}
    svc._symbol_last_venue_ts["ETHUSDT"] = 500_000
    monkeypatch.setattr(alerts.time, "time", lambda: 1000.0)
    assert svc.apply_committed_stop("recommendation", 1, "1680")
    closes = []

    class _Rec:
        async def close_recommendation_async(self, **kw):
            closes.append(kw)

    svc.lifecycle_service = _Rec()
    await _replay(svc, 500_000, "1675")   # before the edit: 1650 in force -> no SL
    assert not closes
    await _replay(svc, 1_500_000, "1675")  # after the edit: 1680 in force -> SL
    assert closes


async def test_replay_without_history_uses_current_stop():
    """No _stop_edits entry: replay evaluates the current stop (control)."""
    svc = _svc()
    trig = _trig()
    trig["targets"] = [{"price": Decimal("2000"), "close_percent": 100.0}]
    svc.active_triggers = {KEY: [trig]}
    svc._replay_horizon_local = {KEY: {1}}
    closes = []

    class _Rec:
        async def close_recommendation_async(self, **kw):
            closes.append(kw)

    svc.lifecycle_service = _Rec()
    await _replay(svc, 500_000, "1640")  # below the current stop 1650 -> SL
    assert closes
