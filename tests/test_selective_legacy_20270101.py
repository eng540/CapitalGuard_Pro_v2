"""Legacy selective recovery: BTC 1228 / ETH item-26 shapes.

ETH zone activated 2026-12-29 07:29:16 UTC, entry 1568, written
stop 1558, targets 1576/1582: final candles prove the stop with
no target touched before it -> CANDLE_PROVEN at the written stop
(-0.64%), no aggTrades (retention expired), no invented result.
BTC shape: ambiguity remains after candle proof and agg retention
is expired -> UNPROVABLE named, disposition stays None.
"""
from datetime import datetime, timezone
from decimal import Decimal

from capitalguard.application.services.selective_recovery_service import (
    SelectiveRecoveryService)
from capitalguard.domain.selective_recovery import (
    Candle, GapState, Influencer, InfluencerKind as IK, PathKind,
    PeriodClass, RecommendationSnapshot, classify_candle)

MIN = 60_000
ETH_ACTIVATED = int(datetime(2026, 12, 29, 7, 29, 16,
                             tzinfo=timezone.utc).timestamp() * 1000)
NOW = int(datetime(2027, 1, 1, 12, 31,
                   tzinfo=timezone.utc).timestamp() * 1000)


def eth_candle(start, high, low, close="1565"):
    return Candle("binance", "futures", "ETHUSDT", start, start + MIN,
                  Decimal("1564"), Decimal(high), Decimal(low),
                  Decimal(close), Decimal("100"), True)


def eth_snapshot():
    return RecommendationSnapshot(
        "26", PathKind.PLAN,
        (Influencer(IK.STOP, "26", Decimal("1558"), direction="LONG"),
         Influencer(IK.TARGET, "26", Decimal("1576"), direction="LONG"),
         Influencer(IK.TARGET, "26", Decimal("1582"), direction="LONG")),
        start_state_proven=True, conditions_versioned_throughout=True,
        external_events_resolved=True)


def test_plan_stop_single_influencer_is_candle_proven_at_written_stop():
    start = ETH_ACTIVATED + 15 * MIN  # 07:44 candle, low <= 1558
    verdict = classify_candle(
        eth_candle(start, "1567", "1557.5", "1560"),
        ("binance", "futures", "ETHUSDT"), [eth_snapshot()])
    assert verdict.classification is PeriodClass.CANDLE_PROVEN
    assert verdict.touched == ("stop",)
    assert verdict.proven_price == Decimal("1558")
    assert verdict.recommendation_id == "26"
    # written-stop result from 1568 is -0.64%
    result = (Decimal("1558") - Decimal("1568")) / Decimal("1568") * 100
    assert abs(result - Decimal("-0.64")) < Decimal("0.01")


def test_plan_stop_with_target_touched_stays_ambiguous():
    verdict = classify_candle(
        eth_candle(ETH_ACTIVATED, "1577", "1557"),
        ("binance", "futures", "ETHUSDT"), [eth_snapshot()])
    assert verdict.classification is PeriodClass.AMBIGUOUS_NEEDS_AGG


def test_eth_legacy_gap_closes_via_candle_proof_without_agg():
    service = SelectiveRecoveryService(enabled=True)
    gap_start = ETH_ACTIVATED + 10 * MIN
    seeded = service.seed_legacy_holds([{
        "key": "ETHUSDT:Futures", "item_type": "recommendation",
        "id": 26, "symbol": "ETHUSDT", "market": "Futures",
        "window_start_ms": gap_start,
        "window_end_ms": gap_start + 10 * MIN,
        "declared_at_ms": gap_start}])
    assert len(seeded) == 1
    gap = seeded[0]
    assert gap.start_time_ms == gap_start
    calls = []

    def fetch_candles(g):
        candles = []
        for i in range(10):
            start = gap_start + i * MIN
            if i == 5:  # stop candle, no target touched
                candles.append(eth_candle(start, "1567", "1557.5"))
            elif i < 5:
                candles.append(eth_candle(start, "1570", "1562"))
            else:
                candles.append(eth_candle(start, "1565", "1550", "1560"))
        return candles

    def engine(g, plan, evidence):
        calls.append([p.classification.value for p in plan.periods])
        proven = [p for p in plan.periods
                   if p.classification is PeriodClass.CANDLE_PROVEN]
        assert len(proven) == 1
        assert proven[0].proven_price == Decimal("1558")
        return "evaluated_by_existing_engine_true_order"

    report = service.run_gap(
        gap, fetch_candles=fetch_candles,
        snapshots_for=lambda g: [eth_snapshot()],
        fetch_agg=lambda t, g: (_ for _ in ()).throw(
            AssertionError("agg must not be fetched")),
        engine_evaluate=engine, now_ms=NOW)
    assert report["status"] == "closed"
    assert gap.state is GapState.CLOSED_PROVEN
    assert calls and "candle_proven" in calls[0]


def test_btc_ambiguous_expired_retention_is_unprovable_named():
    service = SelectiveRecoveryService(enabled=True)
    gap_start = ETH_ACTIVATED
    gap = service.seed_legacy_holds([{
        "key": "BTCUSDT:Futures", "item_type": "recommendation",
        "id": 1228, "symbol": "BTCUSDT", "market": "Futures",
        "window_start_ms": gap_start,
        "window_end_ms": gap_start + 2 * MIN}])[0]
    snap = RecommendationSnapshot(
        "1228", PathKind.SCALAR,
        (Influencer(IK.STOP, "1228", Decimal("90000")),
         Influencer(IK.TARGET, "1228", Decimal("100000"))),
        start_state_proven=True, conditions_versioned_throughout=True,
        external_events_resolved=True)

    def fetch_candles(g):
        return [
            Candle("binance", "futures", "BTCUSDT", gap_start,
                   gap_start + MIN, Decimal("95000"),
                   Decimal("100001"), Decimal("89999"),
                   Decimal("95000"), Decimal("10"), True),
            Candle("binance", "futures", "BTCUSDT", gap_start + MIN,
                   gap_start + 2 * MIN, Decimal("95000"),
                   Decimal("96000"), Decimal("94000"),
                   Decimal("95000"), Decimal("10"), True)]

    report = service.run_gap(
        gap, fetch_candles=fetch_candles,
        snapshots_for=lambda g: [snap],
        fetch_agg=lambda t, g: (_ for _ in ()).throw(
            AssertionError("expired agg must not be fetched whole")),
        engine_evaluate=lambda *a: (_ for _ in ()).throw(
            AssertionError("engine must not invent a result")),
        now_ms=NOW)
    assert report["status"] == "unprovable"
    assert report["reason"] == "retention_expired_no_archive"
    assert gap.state is GapState.UNPROVABLE
    assert gap.disposition is None


def test_unproven_snapshot_never_closes_unprovable():
    service = SelectiveRecoveryService(enabled=True)
    gap_start = ETH_ACTIVATED
    gap = service.on_gap_detected({
        "venue": "binance", "market": "futures", "symbol": "BTCUSDT",
        "cause": "disconnect", "start_time_ms": gap_start,
        "end_time_ms_exclusive": gap_start + MIN})
    snap = RecommendationSnapshot(
        "1228", PathKind.SCALAR,
        (Influencer(IK.STOP, "1228", Decimal("90000")),),
        start_state_proven=False,
        conditions_versioned_throughout=False,
        external_events_resolved=False)
    report = service.run_gap(
        gap,
        fetch_candles=lambda g: [Candle(
            "binance", "futures", "BTCUSDT", gap_start,
            gap_start + MIN, Decimal("95000"), Decimal("96000"),
            Decimal("94000"), Decimal("95000"), Decimal("10"), True)],
        snapshots_for=lambda g: [snap],
        fetch_agg=lambda t, g: [],
        engine_evaluate=lambda *a: None, now_ms=NOW)
    assert report["status"] == "held"
    assert gap.state is not GapState.UNPROVABLE


def test_seed_legacy_holds_idempotent_and_bounds_proven_only():
    service = SelectiveRecoveryService(enabled=True)
    record = {"key": "BTCUSDT:Futures", "item_type": "recommendation",
              "id": 1228, "window_start_ms": ETH_ACTIVATED,
              "window_end_ms": ETH_ACTIVATED + MIN}
    first = service.seed_legacy_holds([record])
    second = service.seed_legacy_holds([record])
    assert first[0] is second[0]
    assert len(service._known_gaps) == 1
    # No proven bounds: recorded unknown, held named, never fetched.
    bare = SelectiveRecoveryService(enabled=True)
    gap = bare.seed_legacy_holds([{
        "key": "ETHUSDT:Futures", "item_type": "recommendation",
        "id": 26}])[0]
    assert gap.start_time_ms is None
    report = bare.run_gap(
        gap, fetch_candles=lambda g: (_ for _ in ()).throw(
            AssertionError("no fetch without proven bounds")),
        snapshots_for=lambda g: [], fetch_agg=lambda t, g: [],
        engine_evaluate=lambda *a: None, now_ms=NOW)
    assert report["status"] == "held"
    assert report["reason"] == "gap_time_bounds_unproven"


def test_snapshot_proven_from_db_and_refused_after_later_event(
        monkeypatch):
    from types import SimpleNamespace
    import capitalguard.application.services.alert_service as alerts
    from capitalguard.domain.selective_recovery import (
        GapCause, MarketGap)
    gap = MarketGap(
        "binance", "futures", "ETHUSDT", GapCause.DISCONNECT,
        start_time_ms=ETH_ACTIVATED + 10 * MIN,
        end_time_ms_exclusive=ETH_ACTIVATED + 20 * MIN)
    trigger = {"id": 26, "item_type": "recommendation",
               "side": "LONG"}
    activated = datetime.fromtimestamp(
        ETH_ACTIVATED / 1000, tz=timezone.utc)
    row = SimpleNamespace(
        asset="ETHUSDT", side="LONG",
        status=SimpleNamespace(value="ACTIVE"),
        activated_at=activated, created_at=activated,
        valid_until=None, entry=Decimal("1568"),
        stop_loss=Decimal("1558"),
        targets=[{"price": "1576", "close_percent": 50},
                 {"price": "1582", "close_percent": 50}],
        order_type=SimpleNamespace(value="LIMIT"),
        native_order_kind="PLAN",
        entry_plan_terms={
            "legs": [{"kind": "LIMIT", "price": "1568",
                      "weight": "100", "price_to": "1572"}],
            "close_interval_ms": None, "close_inclusive": True},
        profit_stop_mode="NONE", break_even_after_profit_pct=None,
        events=[])
    service = object.__new__(alerts.AlertService)

    class _Session:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def get(self, model, item_id):
            return row

    monkeypatch.setattr(alerts, "session_scope", lambda: _Session())
    snap = service._selective_snapshot_for_trigger(
        gap, trigger, "Futures")
    assert snap.start_state_proven
    assert snap.conditions_versioned_throughout
    assert snap.external_events_resolved
    assert snap.path is PathKind.PLAN
    kinds = [(i.kind, i.level) for i in snap.influencers]
    assert (IK.STOP, Decimal("1558")) in kinds
    assert (IK.TARGET, Decimal("1576")) in kinds
    # A later edit event destroys the proof: flags fall back False.
    row.events = [SimpleNamespace(
        id=1, event_type="SL_UPDATED",
        event_timestamp=datetime.fromtimestamp(
            (ETH_ACTIVATED + 30 * MIN) / 1000, tz=timezone.utc),
        event_data={})]
    snap = service._selective_snapshot_for_trigger(
        gap, trigger, "Futures")
    assert not snap.start_state_proven
