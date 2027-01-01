"""Legacy selective recovery: BTC 1228 / ETH item-26 shapes.

ETH zone activated 2026-12-29 07:29:16 UTC, entry 1568, written
stop 1558, targets 1576/1582: final candles prove the stop with
no target touched before it -> CANDLE_PROVEN at the written stop
(-0.64%), no aggTrades (retention expired), no invented result.
BTC shape: ambiguity remains after candle proof and agg retention
is expired -> the period goes through the archive source; only a
checked-absent archive closes UNPROVABLE named, archive prints
that verify close proven, transport failure holds.
"""
from datetime import datetime, timezone
from decimal import Decimal

from capitalguard.application.services.selective_recovery_service import (
    ProvenAbsence, SelectiveRecoveryService)
from capitalguard.domain.selective_recovery import (
    AbsenceEvidence, AggPrint, Candle, GapState, Influencer,
    InfluencerKind as IK, PathKind, PeriodClass,
    RecommendationSnapshot, UnprovableReason, classify_candle)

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

    # The expired ambiguous period MUST reach the archive-capable
    # fetch_agg provider (20501); UNPROVABLE only on its validated
    # proven-absence claim after checking the archive.
    fetched = []

    def fetch_agg(task, g):
        fetched.append((task.start_ms, task.end_ms_exclusive))
        raise ProvenAbsence(AbsenceEvidence(
            reason=UnprovableReason.RETENTION_EXPIRED_NO_ARCHIVE,
            retention_expired=True, self_archive_available=False,
            lawful_source_available=False))

    report = service.run_gap(
        gap, fetch_candles=fetch_candles,
        snapshots_for=lambda g: [snap],
        fetch_agg=fetch_agg,
        engine_evaluate=lambda *a: (_ for _ in ()).throw(
            AssertionError("engine must not invent a result")),
        now_ms=NOW)
    assert fetched == [(gap_start, gap_start + MIN)]
    assert report["status"] == "unprovable"
    assert report["reason"] == "retention_expired_no_archive"
    assert gap.state is GapState.UNPROVABLE
    assert gap.disposition is None


def _btc_ambiguous_gap(service):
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
    return gap, snap, fetch_candles


def test_btc_expired_archive_prints_verify_and_close_proven():
    # Archive prints pass the same coverage/sequence gates: a
    # bracketed consecutive sequence verifies and the existing
    # engine disposition closes the gap -- no UNPROVABLE.
    service = SelectiveRecoveryService(enabled=True)
    gap, snap, fetch_candles = _btc_ambiguous_gap(service)
    start = ETH_ACTIVATED

    def fetch_agg(task, g):
        return [
            AggPrint(10, Decimal("95000"), start - 1000),
            AggPrint(11, Decimal("100000"), start + 10_000),
            AggPrint(12, Decimal("90000"), start + 20_000),
            AggPrint(13, Decimal("95000"), start + MIN)]

    def engine(g, plan, evidence):
        assert [p.agg_id for e in evidence for p in e.prints] == [11, 12]
        assert all(e.verified for e in evidence)
        return "evaluated_by_existing_engine_true_order"

    report = service.run_gap(
        gap, fetch_candles=fetch_candles,
        snapshots_for=lambda g: [snap], fetch_agg=fetch_agg,
        engine_evaluate=engine, now_ms=NOW)
    assert report["status"] == "closed"
    assert gap.state is GapState.CLOSED_PROVEN


def test_btc_expired_archive_transport_failure_holds_not_unprovable():
    service = SelectiveRecoveryService(enabled=True)
    gap, snap, fetch_candles = _btc_ambiguous_gap(service)

    def fetch_agg(task, g):
        raise RuntimeError("vision_archive_unavailable:http_503")

    report = service.run_gap(
        gap, fetch_candles=fetch_candles,
        snapshots_for=lambda g: [snap], fetch_agg=fetch_agg,
        engine_evaluate=lambda *a: (_ for _ in ()).throw(
            AssertionError("no evaluation on transport failure")),
        now_ms=NOW)
    assert report["status"] == "held"
    assert gap.state is not GapState.UNPROVABLE
    assert "transport_failure" in (report["reason"] or "")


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


def test_seed_legacy_holds_writes_nothing_with_flag_off(monkeypatch):
    # Reviewer 20503: the gate is literal -- no durable MarketGap
    # write while evaluation is disabled; seeding on enable.
    from capitalguard.application.services.selective_recovery_service \
        import EVALUATION_ENABLED_ENV
    record = {"key": "BTCUSDT:Futures", "item_type": "recommendation",
              "id": 1228, "window_start_ms": ETH_ACTIVATED,
              "window_end_ms": ETH_ACTIVATED + MIN}
    monkeypatch.delenv(EVALUATION_ENABLED_ENV, raising=False)
    off = SelectiveRecoveryService()  # env-driven, default OFF
    assert off.seed_legacy_holds([record]) == []
    assert off._known_gaps == []
    monkeypatch.setenv(EVALUATION_ENABLED_ENV, "1")
    on = SelectiveRecoveryService()
    seeded = on.seed_legacy_holds([record])
    assert len(seeded) == 1 and len(on._known_gaps) == 1


def test_plan_candle_effect_interleaves_after_earlier_agg(monkeypatch):
    # Reviewer 20499 regression: mixed PLAN period -- an earlier
    # agg point (target/fill carrier) must be emitted and its
    # disposition awaited BEFORE the later plan candle effect is
    # staged through the ordered writer, and a later agg point
    # only after it.  Ledger order is the recorded order.
    import asyncio
    from types import SimpleNamespace
    import capitalguard.application.services.alert_service as alerts
    from capitalguard.domain.selective_recovery import (
        PeriodVerdict, ProofPlan)
    alert = object.__new__(alerts.AlertService)
    alert.active_triggers = {"ETHUSDT:Futures": [{
        "id": 26, "side": "LONG", "native_order_kind": "PLAN"}]}
    alert.price_queue = object()
    alert._bg_loop = SimpleNamespace(is_running=lambda: True)
    order = []

    async def emit(key, records, rows):
        order.append(("emit", [row["T"] for row in rows]))

    def stage(gap, period):
        # Accounting at staging time: the earlier agg disposition
        # is already in the ledger, the later one is not.
        assert order == [("emit", [10_000])]
        order.append(("stage", period.touched))
        return True

    alert._emit_held_points = emit
    alert._stage_selective_plan_period = stage
    real_run = asyncio.run

    def run_sync(coro, loop):
        return SimpleNamespace(
            result=lambda timeout=None: real_run(coro))

    monkeypatch.setattr(alerts.asyncio, "run_coroutine_threadsafe",
                        run_sync)
    plan = ProofPlan(
        gap_scope=("binance", "futures", "ETHUSDT"),
        periods=(PeriodVerdict(
            60_000, 120_000, PeriodClass.CANDLE_PROVEN,
            touched=("stop",), proven_price=Decimal("1558"),
            recommendation_id="26"),),
        capture_tasks=(), coverage_complete=True)
    evidence = [SimpleNamespace(prints=[
        AggPrint(1, Decimal("1576"), 10_000),
        AggPrint(2, Decimal("1560"), 130_000)])]
    gap = SimpleNamespace(market="futures", symbol="ETHUSDT",
                          gap_id=1)
    assert alert._selective_engine_evaluate(gap, plan, evidence) == \
        "evaluated_by_existing_engine_true_order"
    assert order == [("emit", [10_000]), ("stage", ("stop",)),
                     ("emit", [130_000])]


def test_alert_archive_provider_absent_vs_unavailable():
    # Expired windows route to the Vision archive source; checked
    # absence is the only UNPROVABLE path, transport holds named.
    from types import SimpleNamespace
    import pytest
    import capitalguard.application.services.alert_service as alerts
    from capitalguard.infrastructure.market.binance_client import (
        VisionArchiveAbsent, VisionArchiveUnavailable)
    alert = object.__new__(alerts.AlertService)
    task = SimpleNamespace(start_ms=ETH_ACTIVATED,
                           end_ms_exclusive=ETH_ACTIVATED + MIN)
    gap = SimpleNamespace(market="futures", symbol="ETHUSDT")

    class Archive:
        def __init__(self, outcome):
            self.outcome = outcome

        def fetch_vision_agg_trades_bracketed(self, **kw):
            if isinstance(self.outcome, Exception):
                raise self.outcome
            return self.outcome

    stamp = datetime.fromtimestamp(ETH_ACTIVATED / 1000,
                                   tz=timezone.utc)
    alert._selective_candle_client = Archive([
        {"timestamp": stamp, "price": Decimal("1558"),
         "trade_id": 42}])
    prints = alert._selective_fetch_agg(task, gap)
    assert [(p.agg_id, p.event_time_ms) for p in prints] == [
        (42, ETH_ACTIVATED)]

    alert._selective_candle_client = Archive(
        VisionArchiveAbsent("vision_archive_day_absent:2026-12-29"))
    with pytest.raises(ProvenAbsence) as claim:
        alert._selective_fetch_agg(task, gap)
    assert claim.value.absence.validate() is \
        UnprovableReason.RETENTION_EXPIRED_NO_ARCHIVE

    alert._selective_candle_client = Archive(
        VisionArchiveUnavailable("vision_archive_http_503"))
    with pytest.raises(RuntimeError,
                       match="vision_archive_unavailable"):
        alert._selective_fetch_agg(task, gap)


def test_vision_archive_bracketed_checked_status(monkeypatch):
    # Real archive source, mocked transport: bracketed interior,
    # 404 = proven absent, 503 = unavailable (never absence).
    import pytest
    from io import BytesIO
    from zipfile import ZIP_DEFLATED, ZipFile
    import capitalguard.infrastructure.market.binance_client as bc

    start = ETH_ACTIVATED
    rows = [(10, "1560", start - 1000), (11, "1558", start + 5000),
            (12, "1561", start + MIN)]

    def archive_bytes():
        payload = ("agg_trade_id,price,qty,first_trade_id,"
                   "last_trade_id,transact_time,is_buyer_maker,"
                   "is_best_match\n")
        payload += "\n".join(
            f"{i},{p},1,{i},{i},{t},False,True" for i, p, t in rows)
        buffer = BytesIO()
        with ZipFile(buffer, "w", ZIP_DEFLATED) as archive:
            archive.writestr("ETHUSDT-aggTrades-2026-12-29.csv",
                             payload)
        return buffer.getvalue()

    class Response:
        headers = {}

        def __init__(self, status_code, content=b""):
            self.status_code = status_code
            self.content = content

    client = bc.BinanceClient()
    monkeypatch.setattr(
        bc.requests, "get",
        lambda url, **kw: Response(200, archive_bytes()))
    got = client.fetch_vision_agg_trades_bracketed(
        symbol="ETHUSDT", start_ms=start,
        end_ms_exclusive=start + MIN, market="FUTURES")
    assert [row["trade_id"] for row in got] == [10, 11, 12]

    monkeypatch.setattr(bc.requests, "get",
                        lambda url, **kw: Response(404))
    with pytest.raises(bc.VisionArchiveAbsent):
        client.fetch_vision_agg_trades_bracketed(
            symbol="ETHUSDT", start_ms=start,
            end_ms_exclusive=start + MIN, market="FUTURES")

    monkeypatch.setattr(bc.requests, "get",
                        lambda url, **kw: Response(503))
    with pytest.raises(bc.VisionArchiveUnavailable):
        client.fetch_vision_agg_trades_bracketed(
            symbol="ETHUSDT", start_ms=start,
            end_ms_exclusive=start + MIN, market="FUTURES")


def test_seed_bounds_normalized_from_producer_semantics():
    # watermark = last covered id, observed_head = newest seen
    # dropped id: missing interval is [watermark+1, head+1).
    service = SelectiveRecoveryService(enabled=True)
    gap = service.seed_legacy_holds([{
        "key": "ETHUSDT:Futures", "item_type": "recommendation",
        "id": 26, "watermark_agg_id": 99,
        "observed_head_agg_id": 105}])[0]
    assert gap.start_agg_id == 100
    assert gap.end_agg_id_exclusive == 106
    # Empty producer interval seeds no invented id bounds.
    bare = SelectiveRecoveryService(enabled=True)
    gap = bare.seed_legacy_holds([{
        "key": "ETHUSDT:Futures", "item_type": "recommendation",
        "id": 26, "watermark_agg_id": 105,
        "observed_head_agg_id": 105}])[0]
    assert gap.start_agg_id is None
    assert gap.end_agg_id_exclusive is None


def test_archive_partial_day_absent_does_not_close_unprovable():
    # Cross-midnight window: first UTC day archive 404, second
    # day present with required prints.  The present day is
    # captured; absence of one day never closes the whole
    # window UNPROVABLE (reviewer 20589).
    from types import SimpleNamespace
    import capitalguard.application.services.alert_service as alerts
    from capitalguard.infrastructure.market.binance_client import (
        VisionArchiveAbsent)
    alert = object.__new__(alerts.AlertService)
    day = 86_400_000
    start = ETH_ACTIVATED - ETH_ACTIVATED % day + day - 30_000
    task = SimpleNamespace(start_ms=start,
                           end_ms_exclusive=start + 90_000)
    gap = SimpleNamespace(market="futures", symbol="ETHUSDT")
    calls = []

    class Archive:
        def fetch_vision_agg_trades_bracketed(self, **kw):
            calls.append((kw["start_ms"], kw["end_ms_exclusive"]))
            if kw["start_ms"] < start + 30_000:
                raise VisionArchiveAbsent(
                    "vision_archive_day_absent:2026-12-29")
            stamp = datetime.fromtimestamp(
                (start + 40_000) / 1000, tz=timezone.utc)
            return [{"timestamp": stamp, "price": Decimal("1558"),
                     "trade_id": 42}]

    alert._selective_candle_client = Archive()
    prints = alert._selective_fetch_agg_archive(task, gap)
    assert [p.agg_id for p in prints] == [42]
    # Captured day by day: segment split exactly at UTC midnight.
    assert calls == [(start, start + 30_000),
                     (start + 30_000, start + 90_000)]


def _settlement_alert(monkeypatch, cleared, refreshed):
    import asyncio
    from types import SimpleNamespace
    import capitalguard.application.services.alert_service as alerts
    alert = object.__new__(alerts.AlertService)
    alert.active_triggers = {"ETHUSDT:Futures": [
        {"id": 26}, {"id": 27}]}
    alert._bg_loop = SimpleNamespace(is_running=lambda: True)
    alert._evidence_gap_held = {
        ("ETHUSDT:Futures", "recommendation", 26): {
            "key": "ETHUSDT:Futures",
            "item_type": "recommendation", "id": 26,
            "window_start_ms": 1_000, "window_end_ms": 2_000},
        ("ETHUSDT:Futures", "recommendation", 27): {
            "key": "ETHUSDT:Futures",
            "item_type": "recommendation", "id": 27,
            "window_start_ms": 5_000, "window_end_ms": 6_000},
    }

    async def clear(records):
        cleared.extend(r["id"] for r in records)
        return len(records)

    alert._clear_holds = clear
    alert._refresh_card_face = refreshed.append
    alert._live_resync_proven = lambda *a: False
    real_run = asyncio.run
    monkeypatch.setattr(
        alerts.asyncio, "run_coroutine_threadsafe",
        lambda coro, loop: SimpleNamespace(
            result=lambda timeout=None: real_run(coro)))
    return alerts, alert


def test_settlement_scoped_to_gap_window_not_symbol(monkeypatch):
    # Two non-overlapping holds, same symbol: the gap matching
    # the first window settles only it; the second keeps its
    # protection (reviewer 20590).
    cleared, refreshed = [], []
    _alerts, alert = _settlement_alert(monkeypatch, cleared,
                                       refreshed)
    alert._settle_selective_recovery_reports([{
        "status": "unprovable",
        "gap": {"symbol": "ETHUSDT", "market": "futures",
                "start_time_ms": 1_000,
                "end_time_ms_exclusive": 2_000}}])
    assert cleared == [26]
    assert refreshed == [26]


def test_settlement_db_failure_logged_named_hold_stands(
        monkeypatch, caplog):
    # Forced settlement state-read failure: named log, no clear,
    # hold stands (reviewer 20595).
    import logging
    cleared, refreshed = [], []
    alerts, alert = _settlement_alert(monkeypatch, cleared,
                                      refreshed)

    def boom():
        raise RuntimeError("db down")

    monkeypatch.setattr(alerts, "session_scope", boom)
    with caplog.at_level(logging.WARNING):
        alert._settle_selective_recovery_reports([{
            "status": "closed",
            "gap": {"symbol": "ETHUSDT", "market": "futures",
                    "start_time_ms": 1_000,
                    "end_time_ms_exclusive": 2_000}}])
    assert cleared == [] and refreshed == []
    assert "selective settlement state read failed for 26" in \
        caplog.text
    assert "RuntimeError" in caplog.text
