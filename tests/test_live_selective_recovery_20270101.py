"""Live selective-recovery wiring, evaluation only (2027-01-01).

Gap detection -> owner-only durable gap -> capture oldest first ->
final candles exclude, aggTrades for ambiguous only -> verify ->
existing engine in true order.  Default OFF: the catch-up freeze is
not lifted by wiring; UNPROVABLE only on validated proven absence.
"""
from decimal import Decimal

import pytest

from capitalguard.application.services.selective_recovery_service import (
    EVALUATION_ENABLED_ENV, MarketGapRepository, ProvenAbsence,
    SelectiveRecoveryService)
from capitalguard.domain.selective_recovery import (
    AbsenceEvidence, AggPrint, Candle, GapState, Influencer,
    InfluencerKind as IK, PathKind, RecommendationSnapshot,
    UnprovableReason)

T0 = 1_700_000_000_000
MIN = 60_000


def candle(start=T0, h="101", l="99"):
    return Candle("binance", "futures", "BTCUSDT", start, start + MIN,
                  Decimal("100"), Decimal(h), Decimal(l),
                  Decimal("100.5"), Decimal("10"), True)


def snap():
    return RecommendationSnapshot(
        "r1", PathKind.SCALAR,
        (Influencer(IK.TARGET, "r1", Decimal("110")),
         Influencer(IK.STOP, "r1", Decimal("90"))),
        start_state_proven=True, conditions_versioned_throughout=True,
        external_events_resolved=True)


def payload(**kw):
    base = {"venue": "binance", "market": "futures", "symbol": "BTCUSDT",
            "cause": "id_jump", "start_agg_id": 1000,
            "end_agg_id_exclusive": 1010, "start_time_ms": T0,
            "end_time_ms_exclusive": T0 + 2 * MIN, "detected_at_ms": T0}
    base.update(kw)
    return base


def ambiguous_providers(calls, disposition="stop_close_proven"):
    """Two minutes: quiet (excluded) then target+stop both touched."""
    def fetch_candles(gap):
        calls.append(("candles", gap.symbol, gap.start_time_ms))
        return [candle(gap.start_time_ms),
                candle(gap.start_time_ms + MIN, h="111", l="89")]

    def fetch_agg(task, gap):
        calls.append(("agg", task.start_ms, task.end_ms_exclusive))
        start = gap.start_time_ms + MIN
        # predecessor + interior 1005..1009 + successor, shuffled
        prints = [AggPrint(1004, "100", start - 1),
                  AggPrint(1010, "100", start + MIN)]
        prints += [AggPrint(i, "100", start + (i - 1005) * 1000)
                   for i in range(1009, 1004, -1)]
        return prints

    def engine(gap, plan, evidence):
        calls.append(("engine", [p.agg_id for e in evidence
                                 for p in e.prints],
                      [p.classification.value for p in plan.periods]))
        return disposition

    return dict(fetch_candles=fetch_candles,
                snapshots_for=lambda gap: [snap()],
                fetch_agg=fetch_agg, engine_evaluate=engine,
                now_ms=T0 + 2 * MIN)


def test_disabled_by_default_records_gap_but_fetches_and_evaluates_nothing(
        monkeypatch):
    monkeypatch.delenv(EVALUATION_ENABLED_ENV, raising=False)
    service = SelectiveRecoveryService()
    gap = service.on_gap_detected(payload())
    assert gap.state is GapState.OPEN  # recorded owner-only, end proven
    calls = []
    reports = service.run_pending(**ambiguous_providers(calls))
    assert calls == []  # zero fetch, zero evaluation: freeze stands
    assert reports[0]["status"] == "held"
    assert reports[0]["reason"] == \
        "selective_recovery_evaluation_disabled_owner_only"
    assert gap.state is GapState.OPEN and gap.disposition is None


def test_env_flag_enables_evaluation(monkeypatch):
    monkeypatch.setenv(EVALUATION_ENABLED_ENV, "1")
    service = SelectiveRecoveryService()
    service.on_gap_detected(payload())
    calls = []
    reports = service.run_pending(**ambiguous_providers(calls))
    assert reports[0]["status"] == "closed"


def test_candles_first_agg_only_ambiguous_engine_true_order():
    service = SelectiveRecoveryService(enabled=True)
    gap = service.on_gap_detected(payload())
    calls = []
    report = service.run_gap(gap, **ambiguous_providers(calls))
    assert report["status"] == "closed"
    assert report["disposition"] == "stop_close_proven"
    assert gap.state is GapState.CLOSED_PROVEN
    # candles fetched before any agg; agg only for the ambiguous minute
    assert calls[0][0] == "candles"
    agg_calls = [c for c in calls if c[0] == "agg"]
    assert agg_calls == [("agg", T0 + MIN, T0 + 2 * MIN)]
    # engine saw interior prints only, in true agg_id order
    engine_call = [c for c in calls if c[0] == "engine"][0]
    assert engine_call[1] == [1005, 1006, 1007, 1008, 1009]
    assert engine_call[2] == ["excluded_no_effect",
                              "ambiguous_needs_agg"]


def test_all_excluded_closes_no_effect_without_agg_or_engine():
    service = SelectiveRecoveryService(enabled=True)
    gap = service.on_gap_detected(payload(end_time_ms_exclusive=T0 + MIN))
    calls = []

    def fetch_candles(g):
        calls.append("candles")
        return [candle()]

    report = service.run_gap(
        gap, fetch_candles=fetch_candles,
        snapshots_for=lambda g: [snap()],
        fetch_agg=lambda t, g: calls.append("agg"),
        engine_evaluate=lambda *a: calls.append("engine"),
        now_ms=T0 + MIN)
    assert report["status"] == "closed"
    assert report["disposition"] == "no_effect_proven"
    assert calls == ["candles"]


def test_capture_all_oldest_first_before_any_evaluation():
    service = SelectiveRecoveryService(enabled=True)
    newer = service.on_gap_detected(payload(
        symbol="ETHUSDT", start_time_ms=T0 + 60 * MIN,
        end_time_ms_exclusive=T0 + 62 * MIN))
    older = service.on_gap_detected(payload())
    calls = []
    providers = ambiguous_providers(calls)
    # ETH candles must carry its own symbol scope
    base_candles = providers["fetch_candles"]

    def fetch_candles(gap):
        rows = base_candles(gap)
        return [Candle(c.venue, c.market, gap.symbol, c.start_ms,
                       c.end_ms_exclusive, c.open, c.high, c.low,
                       c.close, c.volume, c.is_final) for c in rows]

    providers["fetch_candles"] = fetch_candles
    reports = service.run_pending(gaps=[newer, older], **providers)
    assert [r["status"] for r in reports] == ["closed", "closed"]
    kinds = [c[0] for c in calls]
    # both captures complete before the first evaluation
    assert kinds.index("engine") > max(
        i for i, k in enumerate(kinds) if k == "agg")
    candle_starts = [c[2] for c in calls if c[0] == "candles"]
    assert candle_starts == [T0, T0 + 60 * MIN]  # oldest retention first


def test_redetection_merges_and_extends_one_gap_never_duplicates():
    service = SelectiveRecoveryService(enabled=True)
    gap = service.on_gap_detected(payload(end_agg_id_exclusive=None,
                                          end_time_ms_exclusive=None))
    assert gap.state is GapState.SUSPECTED  # end unknown yet
    again = service.on_gap_detected(payload(
        end_agg_id_exclusive=1020, end_time_ms_exclusive=T0 + 3 * MIN))
    assert again is gap
    assert gap.state is GapState.OPEN
    assert gap.end_agg_id_exclusive == 1020
    # a smaller re-detection never shrinks the proven end
    service.on_gap_detected(payload(end_agg_id_exclusive=1010,
                                    end_time_ms_exclusive=T0 + MIN))
    assert gap.end_agg_id_exclusive == 1020
    assert len(service._known_gaps) == 1


def test_gap_without_time_bounds_held_named_never_fetched_whole():
    service = SelectiveRecoveryService(enabled=True)
    gap = service.on_gap_detected(payload(start_time_ms=None,
                                          end_time_ms_exclusive=None))
    calls = []
    report = service.run_gap(gap, **ambiguous_providers(calls))
    assert report["status"] == "held"
    assert report["reason"] == "gap_time_bounds_unproven"
    assert calls == []  # no old full catch-up substitute
    assert gap.disposition is None


def test_transport_failure_holds_never_unprovable():
    service = SelectiveRecoveryService(enabled=True)
    gap = service.on_gap_detected(payload())
    providers = ambiguous_providers([])

    def fetch_agg(task, g):
        raise ConnectionError("down")

    providers["fetch_agg"] = fetch_agg
    report = service.run_gap(gap, **providers)
    assert report["status"] == "held"
    assert "transport_failure" in report["reason"]
    assert gap.state is GapState.OPEN
    assert gap.unprovable_reason is None


def test_unprovable_only_on_validated_proven_absence():
    service = SelectiveRecoveryService(enabled=True)
    gap = service.on_gap_detected(payload())
    providers = ambiguous_providers([])

    def weak_claim(task, g):
        raise ProvenAbsence(AbsenceEvidence(
            reason=UnprovableReason.PROVEN_ABSENT_REPEATED,
            proven_absent_count=1))

    providers["fetch_agg"] = weak_claim
    report = service.run_gap(gap, **providers)
    assert report["status"] == "held"
    assert "unprovable_claim_refused" in report["reason"]
    assert gap.state is not GapState.UNPROVABLE

    def proven(task, g):
        raise ProvenAbsence(AbsenceEvidence(
            reason=UnprovableReason.PROVEN_ABSENT_REPEATED,
            proven_absent_count=3))

    providers["fetch_agg"] = proven
    report = service.run_gap(gap, **providers)
    assert report["status"] == "unprovable"
    assert report["reason"] == "proven_absent_repeated"
    assert gap.state is GapState.UNPROVABLE
    assert gap.disposition is None  # named, never invented


def test_missing_context_bracket_refuses_verification_by_name():
    service = SelectiveRecoveryService(enabled=True)
    gap = service.on_gap_detected(payload())
    providers = ambiguous_providers([])

    def fetch_agg(task, g):  # interior only: no predecessor/successor
        start = T0 + MIN
        return [AggPrint(i, "100", start + (i - 1005) * 1000)
                for i in range(1005, 1010)]

    providers["fetch_agg"] = fetch_agg
    report = service.run_gap(gap, **providers)
    assert report["status"] == "held"
    assert "agg_id_range_unproven" in report["reason"]
    assert gap.disposition is None


def test_gap_views_owner_only_never_user_visible():
    service = SelectiveRecoveryService(enabled=True)
    gap = service.on_gap_detected(payload())
    assert service.owner_gap_view(gap)["owner_only"] is True
    assert service.user_visible_gap_view(gap) is None


def test_durable_intake_merges_in_repository_and_manifests_evidence():
    sqlalchemy = pytest.importorskip("sqlalchemy")
    from sqlalchemy.orm import sessionmaker
    from capitalguard.infrastructure.db.models.base import Base
    from capitalguard.infrastructure.db.models.market_gap import (
        MarketGapEvidenceRow, MarketGapRow)
    engine = sqlalchemy.create_engine("sqlite://")
    Base.metadata.create_all(
        engine, tables=[MarketGapRow.__table__,
                        MarketGapEvidenceRow.__table__])
    session = sessionmaker(bind=engine)()
    repo = MarketGapRepository(session)
    service = SelectiveRecoveryService(repo, enabled=True)
    gap = service.on_gap_detected(payload())
    session.commit()
    assert gap.gap_id is not None
    again = service.on_gap_detected(payload(end_agg_id_exclusive=1015))
    assert again.gap_id == gap.gap_id  # merged, not duplicated
    assert session.query(MarketGapRow).count() == 1
    calls = []
    report = service.run_gap(again, **ambiguous_providers(calls))
    session.commit()
    assert report["status"] == "closed"
    kinds = {(r.kind, r.verified)
             for r in session.query(MarketGapEvidenceRow).all()}
    assert ("candle", True) in kinds
    assert ("proof_plan", True) in kinds
    assert ("agg", True) in kinds
    assert repo.get(gap.gap_id).state is GapState.CLOSED_PROVEN


# ------------------------------------------------------- feed detection

@pytest.mark.asyncio
async def test_feed_id_jump_notifies_sink_owner_only_once():
    import asyncio
    from unittest.mock import AsyncMock

    from capitalguard.infrastructure.market.ws_client import BinanceWSClient
    rows = [{"a": 1001, "p": "101", "T": T0 + 1000},
            {"a": 1002, "p": "102", "T": T0 + 2000}]
    client = BinanceWSClient(rest_get=AsyncMock(return_value=rows))
    seen = []

    async def handler(payload):
        seen.append(payload)

    client.handler = handler
    service = SelectiveRecoveryService()  # disabled: record only
    client.set_gap_sink(service.on_gap_detected)

    def tick(agg_id, ts):
        return {"symbol": "BTCUSDT", "price": 100.0, "venue_ts": ts,
                "agg_id": agg_id}

    await client._route_tick(tick(1000, T0))
    await client._route_tick(tick(1003, T0 + 3000))  # 1001-1002 missing
    for _ in range(100):
        if not client._backfill_tasks:
            break
        await asyncio.wait(client._backfill_tasks, timeout=1)
    assert len(service._known_gaps) == 1
    gap = service._known_gaps[0]
    assert (gap.start_agg_id, gap.end_agg_id_exclusive) == (1001, 1003)
    assert (gap.start_time_ms, gap.end_time_ms_exclusive) == (T0, T0 + 3000)
    assert gap.cause.value == "id_jump"
    assert gap.state is GapState.OPEN
    # the sink payload never reaches the tick handler / user surface
    assert all("owner_only" not in p for p in seen)


@pytest.mark.asyncio
async def test_feed_without_sink_and_sink_failure_leave_feed_unchanged():
    import asyncio
    from unittest.mock import AsyncMock

    from capitalguard.infrastructure.market.ws_client import BinanceWSClient
    rows = [{"a": 11, "p": "101", "T": 1001},
            {"a": 12, "p": "102", "T": 1002}]

    async def run(sink):
        client = BinanceWSClient(rest_get=AsyncMock(return_value=rows))
        seen = []

        async def handler(payload):
            seen.append(payload)

        client.handler = handler
        if sink is not None:
            client.set_gap_sink(sink)
        await client._route_tick({"symbol": "BTCUSDT", "price": 100.0,
                                  "venue_ts": 1000, "agg_id": 10})
        await client._route_tick({"symbol": "BTCUSDT", "price": 103.0,
                                  "venue_ts": 1003, "agg_id": 13})
        for _ in range(100):
            if not client._backfill_tasks:
                break
            await asyncio.wait(client._backfill_tasks, timeout=1)
        return client, seen

    plain_client, plain_seen = await run(None)
    assert "BTCUSDT" not in plain_client._degraded

    def boom(payload):
        raise RuntimeError("sink down")

    sink_client, sink_seen = await run(boom)
    assert "BTCUSDT" not in sink_client._degraded
    assert [p.get("control") or p["agg_id"] for p in sink_seen] == \
        [p.get("control") or p["agg_id"] for p in plain_seen]


def test_gap_sink_transient_failure_renotifies_once_without_duplicate():
    from capitalguard.infrastructure.market.ws_client import BinanceWSClient
    client = BinanceWSClient()
    client._last_agg_id["BTCUSDT"] = 1000
    client._observed_head["BTCUSDT"] = 1003
    client._gap_time_hint["BTCUSDT"] = (T0, T0 + 3000)
    service = SelectiveRecoveryService()  # disabled: record only
    attempts = []
    delivered = []

    def flaky_sink(payload):
        attempts.append(payload)
        if len(attempts) == 1:
            raise RuntimeError("transient sink failure")
        delivered.append(payload)
        return service.on_gap_detected(payload)

    client.set_gap_sink(flaky_sink)
    client._notify_gap("BTCUSDT", "id_jump")  # fails: nothing recorded
    assert delivered == []
    assert service._known_gaps == []
    assert "BTCUSDT" not in client._gap_notified  # no dedupe on failure

    client._notify_gap("BTCUSDT", "id_jump")  # re-notified, now succeeds
    assert len(attempts) == 2
    assert len(delivered) == 1  # exactly one actual arrival
    assert delivered[0]["owner_only"] is True
    assert len(service._known_gaps) == 1
    gap = service._known_gaps[0]
    assert (gap.start_agg_id, gap.end_agg_id_exclusive) == (1001, 1003)
    assert (gap.start_time_ms, gap.end_time_ms_exclusive) == (T0, T0 + 3000)

    client._notify_gap("BTCUSDT", "id_jump")  # recorded: deduped, quiet
    assert len(attempts) == 2
    assert len(delivered) == 1
    assert len(service._known_gaps) == 1


def test_price_streamer_forwards_gap_sink_to_both_clients():
    from types import SimpleNamespace

    from capitalguard.infrastructure.sched.price_streamer import (
        PriceStreamer)
    streamer = object.__new__(PriceStreamer)
    got = []
    streamer.client = SimpleNamespace(
        set_gap_sink=lambda sink: got.append(("futures", sink)))
    streamer.spot_client = SimpleNamespace(
        set_gap_sink=lambda sink: got.append(("spot", sink)))
    sentinel = object()
    streamer.set_gap_sink(sentinel)
    assert got == [("futures", sentinel), ("spot", sentinel)]
