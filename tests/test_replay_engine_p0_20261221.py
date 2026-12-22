"""P0 simulation-engine batch: honest AMBIGUOUS and entry-candle target order.

1) A stop/target collision the intra-candle resolver cannot prove (AMBIGUOUS,
   or NONE) records an AMBIGUOUS event with price None and closes with no
   invented outcome instead of crashing on int('MBIGUOUS').
2) A target inside the entry candle is taken only when the fill order is
   proven at the open (GAP_OPEN / IMMEDIATE); a TOUCH fill takes no target in
   its fill candle (same rule as entry_zones / historical_target_observations),
   in both the plain path and the close-conditioned-stop path. The stop rule
   is unchanged.
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

import pytest

from capitalguard.application.services import entry_zones
from capitalguard.application.services.historical_market_replay_service import (
    HistoricalMarketReplayService,
    MarketCandle,
)
from capitalguard.infrastructure.db.models import HistoricalReplayRun
from capitalguard.infrastructure.market.intra_candle_resolver import AmbiguityResolution
from tests.test_g6_annual_macro_replay import _setup

UTC = timezone.utc
D0 = datetime(2025, 1, 1, 12, 30, tzinfo=UTC)


def _candle(minute, o, h, l, c):
    return MarketCandle(
        asset="BTCUSDT", market="Futures", open_time=D0 + timedelta(minutes=minute),
        open=Decimal(str(o)), high=Decimal(str(h)), low=Decimal(str(l)),
        close=Decimal(str(c)), volume=Decimal("1"), data_source="BINANCE_FUTURES",
    )


def _signal(db_session):
    signal, bridge = _setup(db_session)
    signal.decision_timestamp = D0
    signal.side = "LONG"
    signal.entry = Decimal("100")
    signal.stop_loss = Decimal("90")
    signal.targets = [{"price": "110", "close_percent": 100}]
    db_session.flush()
    return signal, bridge


def _run_row(db_session, signal, bridge):
    run = HistoricalReplayRun(
        run_ref=f"P0-{uuid4().hex[:20]}", signal_id=signal.id, materialization_id=bridge.id,
        request_fingerprint=uuid4().hex + uuid4().hex, replay_version="test",
        policy_version="test", window_start=D0, window_end=D0 + timedelta(hours=2),
    )
    db_session.add(run)
    db_session.flush()
    return run


def _types(events):
    return [str(e.event_type) for e in events]


def test_unprovable_stop_target_collision_records_ambiguous_not_crash(db_session):
    signal, bridge = _signal(db_session)
    run = _run_row(db_session, signal, bridge)

    class FailingClient:
        def fetch_agg_trades(self, **kwargs):
            raise RuntimeError("agg trades unavailable")

    events = HistoricalMarketReplayService().replay_candles(
        db_session, signal_id=signal.id, replay_end=D0 + timedelta(hours=2), interval="1m",
        replay_run_id=run.id, resolver_client=FailingClient(),
        candles=[
            _candle(0, 100, 101, 99, 100),    # TOUCH fill at 100
            _candle(1, 100, 111, 89, 100),    # stop and target collide, order unprovable
            _candle(2, 100, 111, 99, 110),    # after the ambiguous close: nothing more
        ],
    )
    assert _types(events) == ["ACTIVATED", "AMBIGUOUS"]
    ambiguous = events[-1]
    assert ambiguous.price is None
    assert ambiguous.replay_status == "AMBIGUOUS"
    assert set(ambiguous.event_data["possible_events"]) == {"SL", "TP1"}


def test_resolver_none_is_also_honest_ambiguity(db_session):
    signal, bridge = _signal(db_session)
    run = _run_row(db_session, signal, bridge)
    service = HistoricalMarketReplayService()
    service.intra_candle_resolver = type("Stub", (), {
        "resolve": lambda self, **kwargs: AmbiguityResolution(
            "NONE", "NO_TRIGGER", "AGG_TRADES_EMPTY_OR_NO_TRIGGER", Decimal("1"), {}),
    })()
    events = service.replay_candles(
        db_session, signal_id=signal.id, replay_end=D0 + timedelta(hours=2), interval="1m",
        replay_run_id=run.id,
        candles=[_candle(0, 100, 101, 99, 100), _candle(1, 100, 111, 89, 100)],
    )
    assert _types(events) == ["ACTIVATED", "AMBIGUOUS"]
    assert events[-1].price is None and events[-1].replay_status == "AMBIGUOUS"
    assert set(events[-1].event_data["possible_events"]) == {"SL", "TP1"}


def test_touch_fill_takes_no_target_in_its_fill_candle(db_session):
    signal, _ = _signal(db_session)
    events = HistoricalMarketReplayService().replay_candles(
        db_session, signal_id=signal.id, replay_end=D0 + timedelta(hours=2), interval="1m",
        candles=[
            _candle(0, 105, 111, 99, 105),    # target reached, then entry touched: order unproven
            _candle(1, 105, 111, 104, 110),   # target reached again after the fill: taken here
        ],
    )
    assert _types(events) == ["ACTIVATED", "TP1"]
    assert events[0].event_data["fill_kind"] == "TOUCH"
    assert events[1].event_timestamp.replace(tzinfo=UTC) == D0 + timedelta(minutes=1)


def test_gap_open_fill_takes_target_in_its_fill_candle(db_session):
    signal, _ = _signal(db_session)
    events = HistoricalMarketReplayService().replay_candles(
        db_session, signal_id=signal.id, replay_end=D0 + timedelta(hours=2), interval="1m",
        candles=[
            _candle(0, 105, 106, 104, 105),   # reference price, no fill
            _candle(1, 99, 111, 98, 110),     # opens beyond entry: fill at open, target after
        ],
    )
    assert _types(events) == ["ACTIVATED", "TP1"]
    assert events[0].event_data["fill_kind"] == "GAP_OPEN"
    assert events[1].event_timestamp.replace(tzinfo=UTC) == D0 + timedelta(minutes=1)


def test_immediate_fill_takes_target_in_its_fill_candle(db_session, monkeypatch):
    monkeypatch.setattr(entry_zones, "IMMEDIATE_EXECUTION_ENABLED", True)
    signal, _ = _signal(db_session)
    events = HistoricalMarketReplayService().replay_candles(
        db_session, signal_id=signal.id, replay_end=D0 + timedelta(hours=2), interval="1m",
        candles=[_candle(0, 99, 111, 98, 110)],
    )
    assert _types(events) == ["ACTIVATED", "TP1"]
    assert events[0].event_data["fill_kind"] == "IMMEDIATE"


def test_open_exactly_at_entry_proves_fill_at_open_and_takes_target(db_session):
    signal, _ = _signal(db_session)
    events = HistoricalMarketReplayService().replay_candles(
        db_session, signal_id=signal.id, replay_end=D0 + timedelta(hours=2), interval="1m",
        candles=[_candle(0, 100, 111, 99, 110)],
    )
    assert _types(events) == ["ACTIVATED", "TP1"]


def test_touch_fill_stop_still_hits_in_entry_candle(db_session):
    signal, _ = _signal(db_session)
    events = HistoricalMarketReplayService().replay_candles(
        db_session, signal_id=signal.id, replay_end=D0 + timedelta(hours=2), interval="1m",
        candles=[_candle(0, 105, 111, 89, 95)],
    )
    assert _types(events) == ["ACTIVATED", "SL"]
    assert events[-1].price == Decimal("90")


def test_close_conditioned_stop_path_touch_fill_takes_no_target_in_fill_candle(db_session):
    signal, _ = _signal(db_session)
    events = HistoricalMarketReplayService().replay_candles(
        db_session, signal_id=signal.id, replay_end=D0 + timedelta(hours=2), interval="1m",
        stop_close_tf=timedelta(days=1),
        candles=[
            _candle(0, 105, 111, 99, 105),
            _candle(1, 105, 111, 104, 110),
        ],
    )
    assert _types(events) == ["ACTIVATED", "TP1"]
    assert events[0].event_data["fill_kind"] == "TOUCH"
    assert events[1].event_timestamp.replace(tzinfo=UTC) == D0 + timedelta(minutes=1)


def test_close_conditioned_stop_path_gap_open_fill_takes_target_in_fill_candle(db_session):
    signal, _ = _signal(db_session)
    events = HistoricalMarketReplayService().replay_candles(
        db_session, signal_id=signal.id, replay_end=D0 + timedelta(hours=2), interval="1m",
        stop_close_tf=timedelta(days=1),
        candles=[
            _candle(0, 105, 106, 104, 105),
            _candle(1, 99, 111, 98, 110),
        ],
    )
    assert _types(events) == ["ACTIVATED", "TP1"]
    assert events[0].event_data["fill_kind"] == "GAP_OPEN"
    assert events[1].event_timestamp.replace(tzinfo=UTC) == D0 + timedelta(minutes=1)


# --- Reviewer acceptance spec 14758 (#1064 treatment): weighted LONG
# 100 (60%) / 95 (40%), stop 90, targets 110/120. No second-entry
# cancellation except after a recorded target exit proven to precede it;
# ENTRY2 before SL on a proven crossing; a raw touch inside a candle range
# proves no order. Plain stop and close-conditioned stop, on a G6 replay
# run, with the recorded events re-read from the database.

def _weighted_signal(db_session):
    signal, bridge = _signal(db_session)
    signal.targets = [{"price": "110", "close_percent": 50},
                      {"price": "120", "close_percent": 50}]
    bridge.provenance_json = {
        **(bridge.provenance_json or {}),
        "entry_levels": [{"price": "100", "weight_pct": "60"},
                         {"price": "95", "weight_pct": "40"}],
    }
    db_session.flush()
    return signal, bridge


def _recorded_types(db_session, run):
    from sqlalchemy import select

    from capitalguard.infrastructure.db.models import HistoricalSignalEvent

    rows = db_session.execute(
        select(HistoricalSignalEvent)
        .where(HistoricalSignalEvent.replay_run_id == run.id)
        .order_by(HistoricalSignalEvent.id)
    ).scalars().all()
    return [str(r.event_type) for r in rows]


def _weighted_run(db_session, candles, *, close_tf=False):
    signal, bridge = _weighted_signal(db_session)
    run = _run_row(db_session, signal, bridge)
    events = HistoricalMarketReplayService().replay_candles(
        db_session, signal_id=signal.id, replay_end=D0 + timedelta(hours=2),
        interval="1m", replay_run_id=run.id,
        stop_close_tf=timedelta(hours=1) if close_tf else None,
        candles=candles,
    )
    assert _recorded_types(db_session, run) == _types(events)
    return events


@pytest.mark.parametrize("close_tf", [False, True])
def test_acceptance_1_unresolved_entry_candle_touch_neither_takes_target_nor_cancels_entry2(db_session, close_tf):
    # Target touched inside the TOUCH-fill candle: order unproven, so the
    # entry candle records ACTIVATED only and the pending second leg is
    # NOT cancelled; reaching 95 afterwards fills ENTRY2 exactly once,
    # with no invented target.
    events = _weighted_run(db_session, [
        _candle(0, 105, 111, 99, 105),
        _candle(1, 102, 103, 94, 96),
    ], close_tf=close_tf)
    assert _types(events) == ["ACTIVATED", "ENTRY2"]
    assert events[1].price == Decimal("95")


@pytest.mark.parametrize("close_tf", [False, True])
def test_acceptance_2_proven_partial_target_before_entry2_cancels_it(db_session, close_tf):
    # TP1 recorded in its own candle (95 untouched) before any second
    # fill: the second leg is cancelled, a later touch of 95 fills
    # nothing, and TP2 closes the position (CLOSED_TARGETS) with no
    # return from the unfilled 40%.
    events = _weighted_run(db_session, [
        _candle(0, 100, 106, 99, 102),
        _candle(1, 108, 111, 107, 110),
        _candle(2, 100, 101, 94, 96),
        _candle(3, 115, 121, 114, 120),
    ], close_tf=close_tf)
    assert _types(events) == ["ACTIVATED", "TP1", "TP2"]


def test_acceptance_3_proven_crossing_records_entry2_before_sl(db_session):
    # Ordered proof 100 -> 95 -> 90: ENTRY2 is recorded before SL and
    # both legs take the stop (CLOSED_STOP).
    events = _weighted_run(db_session, [
        _candle(0, 105, 106, 99, 102),
        _candle(1, 102, 103, 94, 96),
        _candle(2, 96, 97, 89, 91),
    ])
    assert _types(events) == ["ACTIVATED", "ENTRY2", "SL"]
    assert events[-1].price == Decimal("90")


def test_acceptance_3_close_conditioned_stop_records_entry2_before_sl(db_session):
    # Close-conditioned stop: the tf-close candle closes beyond the stop.
    events = _weighted_run(db_session, [
        _candle(0, 105, 106, 99, 102),
        _candle(1, 102, 103, 94, 96),
        _candle(29, 96, 97, 88, 89),
    ], close_tf=True)
    assert _types(events) == ["ACTIVATED", "ENTRY2", "SL"]
    assert events[-1].price == Decimal("89")


def test_acceptance_3_g6_entry_candle_stop_records_entry2_before_sl(db_session):
    # G6 stop in the entry candle itself (raw target touch unproven, no
    # target recorded): the proven crossing of 95 before 90 still
    # records ENTRY2 before SL on the replay-run path.
    events = _weighted_run(db_session, [
        _candle(0, 105, 111, 89, 95),
    ])
    assert _types(events) == ["ACTIVATED", "ENTRY2", "SL"]


def test_acceptance_3_gap_below_stop_produces_no_proven_entry2(db_session):
    # Gap control: opening below the stop with no observed crossing of
    # 95 produces no proven second fill.
    events = _weighted_run(db_session, [
        _candle(0, 105, 106, 99, 102),
        _candle(1, 85, 86, 84, 85),
    ])
    assert _types(events) == ["ACTIVATED", "SL"]


def test_close_conditioned_entry_candle_uncounted_target_still_fills_entry2_before_sl(db_session):
    # Reviewer blocker 14833: one candle crosses entry 100 (TOUCH), touches
    # TP1 110 (uncounted: order unproven), crosses leg 2 at 95, and closes
    # beyond the 1m close-conditioned stop 90. The uncounted target touch
    # must not block ENTRY2: ACTIVATED -> ENTRY2@95 -> SL@89, no TP.
    signal, bridge = _weighted_signal(db_session)
    run = _run_row(db_session, signal, bridge)
    events = HistoricalMarketReplayService().replay_candles(
        db_session, signal_id=signal.id, replay_end=D0 + timedelta(hours=2),
        interval="1m", replay_run_id=run.id,
        stop_close_tf=timedelta(minutes=1),
        candles=[_candle(0, 105, 111, 88, 89)],
    )
    assert _recorded_types(db_session, run) == _types(events)
    assert _types(events) == ["ACTIVATED", "ENTRY2", "SL"]
    assert events[1].price == Decimal("95")
    assert events[-1].price == Decimal("89")
