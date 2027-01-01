"""Architecture phase 1: shadow market event log acceptance."""
import asyncio
import copy

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from capitalguard.application.services.event_log_shadow import (
    EventLogShadowWriter)
from capitalguard.domain.market_event import event_from_payload
from capitalguard.infrastructure.db.models.base import Base
from capitalguard.infrastructure.db.models.event_log import (
    MarketEventBatchHead, MarketEventLog,
    MarketEventLogAnchor)
from capitalguard.infrastructure.db.models.evaluation_checkpoint import (
    EvaluationCheckpoint, EvaluationIntervalDeposit, EvaluationResult)
from capitalguard.infrastructure.db.models.progress_checkpoint import (
    EvidenceManifest, MarketEventReceipt, PathProgressCheckpoint)

SCOPE = ("binance", "Futures", "BTCUSDT")


@pytest.fixture()
def writer(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'eventlog.sqlite'}")
    Base.metadata.create_all(
        engine, tables=[EvaluationCheckpoint.__table__,
                        EvaluationIntervalDeposit.__table__,
                        EvaluationResult.__table__,
                        MarketEventLog.__table__,
                        MarketEventBatchHead.__table__,
          MarketEventLogAnchor.__table__, PathProgressCheckpoint.__table__,
                        MarketEventReceipt.__table__,
                        EvidenceManifest.__table__])
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    return EventLogShadowWriter(factory, enabled=True, max_queue=10, batch_size=5)


def tick(agg_id, price=49735.0, replay=False, ts=1798670000000):
    return {"symbol": "BTCUSDT", "market": "Futures", "price": price,
            "venue_ts": ts + agg_id, "agg_id": agg_id, "replay": replay}


def events(payloads):
    return [event_from_payload(p, market="Futures", receive_time_ms=1)
            for p in payloads]


def test_live_backfill_merge_one_key(writer):
    writer.write_events(events([tick(1), tick(2)]))
    writer.write_events(events([tick(2, replay=True), tick(3, replay=True)]))
    session = writer._session_factory()
    rows = session.query(MarketEventLog).order_by(
        MarketEventLog.agg_id).all()
    assert [r.agg_id for r in rows] == [1, 2, 3]
    assert rows[1].sources == "backfill+live"
    assert writer.verify_chain(SCOPE)["ok"]


def test_conflicting_source_named_not_chosen(writer):
    writer.write_events(events([tick(1, price=100.0)]))
    writer.write_events(events([tick(1, price=101.0, replay=True)]))
    session = writer._session_factory()
    row = session.query(MarketEventLog).one()
    assert row.price == "100"
    report = writer.report()
    assert report["conflicts"] == 1
    assert report["degraded_scopes"]


def test_duplicate_inside_batch_and_restart_no_duplicate_effect(writer):
    writer.write_events(events([tick(1), tick(1), tick(2)]))
    # Repeated restart: a fresh writer over the same DB rewrites nothing.
    again = EventLogShadowWriter(writer._session_factory, enabled=True)
    assert again.write_events(events([tick(1), tick(2)])) == 0
    session = writer._session_factory()
    assert session.query(MarketEventLog).count() == 2
    assert writer.verify_chain(SCOPE)["ok"]


def test_tamper_forms_detected(writer):
    writer.write_events(events([tick(1), tick(2)]))
    writer.write_events(events([tick(3), tick(4)]))
    session = writer._session_factory()
    row = session.query(MarketEventLog).filter_by(agg_id=3).one()
    row.price = "999"
    session.commit()
    result = writer.verify_chain(SCOPE)
    assert not result["ok"]
    assert any(p.startswith("event_tampered:2:3")
               for p in result["problems"])


def test_deleted_batch_detected(writer):
    writer.write_events(events([tick(1)]))
    writer.write_events(events([tick(2)]))
    session = writer._session_factory()
    session.query(MarketEventBatchHead).filter_by(batch_seq=1).delete()
    session.commit()
    result = writer.verify_chain(SCOPE)
    assert not result["ok"]
    assert any("missing_batch_seq" in p or "prev_link" in p
               for p in result["problems"])


def test_window_event_covers_interval(writer):
    payload = {"symbol": "BTCUSDT", "market": "Futures", "price": 110.0,
               "low": 90.0, "high": 120.0, "close": 110.0,
               "venue_ts": 1000, "venue_ts_end": 2000, "agg_id": 100,
               "replay": True, "window": 50,
               "legs": [(90.0, 120.0, 110.0, 1000, 2000, 100, 50)]}
    writer.write_events(events([payload]))
    session = writer._session_factory()
    head = session.query(MarketEventBatchHead).one()
    assert (head.id_min, head.id_max) == (51, 100)
    assert writer.verify_chain(SCOPE)["ok"]


def test_offer_never_blocks_or_mutates_and_kill_switch(writer):
    payload = tick(1)
    original = copy.deepcopy(payload)
    for agg_id in range(1, 30):  # queue max 10: overflow declared
        writer.offer(tick(agg_id), market="Futures")
    report = writer.report()
    assert report["overflow_dropped"] > 0
    assert payload == original
    writer.set_enabled(False)
    assert writer.offer(tick(100), market="Futures") is False


def test_flush_writes_queued_events(writer):
    async def run():
        writer.offer(tick(1), market="Futures")
        writer.offer(tick(2), market="Futures")
        return await writer.flush_once()
    assert asyncio.run(run()) == 2
    assert writer.report()["written"] == 2
    assert writer.verify_chain(SCOPE)["ok"]


def test_conflict_covers_fingerprinted_window_fields(writer):
    base = {"symbol": "BTCUSDT", "market": "Futures", "price": 110.0,
            "low": 90.0, "high": 120.0, "close": 110.0,
            "venue_ts": 1000, "venue_ts_end": 2000, "agg_id": 100,
            "replay": True, "window": 50,
            "legs": [(90.0, 120.0, 110.0, 1000, 2000, 100, 50)]}
    writer.write_events(events([base]))
    for change in ({"low": 91.0}, {"high": 121.0},
                   {"venue_ts_end": 2001},
                   {"legs": [(91.0, 120.0, 110.0, 1000, 2000, 100, 50)]}):
        writer.write_events(events([{**base, **change}]))
    assert writer.report()["conflicts"] == 4


def test_flush_failure_retains_batch_until_write_succeeds(writer):
    calls = {"n": 0}
    real = writer.write_events

    def flaky(batch):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("db down")
        return real(batch)

    writer.write_events = flaky

    async def run():
        writer.offer(tick(1), market="Futures")
        writer.offer(tick(2), market="Futures")
        assert await writer.flush_once() == 0
        assert writer.report()["pending_retained"] == 2
        assert writer.report()["degraded_scopes"]
        return await writer.flush_once()

    assert asyncio.run(run()) == 2
    assert writer.report()["written"] == 2
    assert writer.verify_chain(SCOPE)["ok"]


def test_stop_while_disabled_writes_nothing(writer):
    async def run():
        writer.offer(tick(1), market="Futures")
        writer.set_enabled(False)
        await writer.stop()

    asyncio.run(run())
    session = writer._session_factory()
    assert session.query(MarketEventLog).count() == 0
    assert writer.report()["dropped_disabled"] == 1


def test_default_disabled_and_byte_caps(writer):
    fresh = EventLogShadowWriter(writer._session_factory)
    assert fresh.enabled is False
    assert fresh.offer(tick(1), market="Futures") is False
    capped = EventLogShadowWriter(
        writer._session_factory, enabled=True, max_queue=1000,
        max_queue_bytes=1024)
    accepted = sum(capped.offer(tick(i), market="Futures")
                   for i in range(1, 100))
    assert 0 < accepted < 99
    assert capped.report()["overflow_dropped"] > 0
    assert capped.report()["queued_bytes"] <= 1024


def test_retention_cap_stops_shadow_without_deleting(writer):
    small = EventLogShadowWriter(
        writer._session_factory, enabled=True, max_total_bytes=1024)
    small.write_events(events([tick(i) for i in range(1, 4)]))
    session = writer._session_factory()
    count = session.query(MarketEventLog).count()
    assert count == 3
    small.write_events(events([tick(i) for i in range(100, 130)]))
    assert small.report()["retention_blocked"] > 0
    assert session.query(MarketEventLog).count() == count
    assert small.report()["degraded_scopes"]


def test_tail_batch_deletion_detected_by_anchor(writer):
    writer.write_events(events([tick(1)]))
    writer.write_events(events([tick(2)]))
    session = writer._session_factory()
    session.query(MarketEventLog).filter_by(batch_seq=2).delete()
    session.query(MarketEventBatchHead).filter_by(batch_seq=2).delete()
    session.commit()
    result = writer.verify_chain(SCOPE)
    # The tail anchor (same transaction as the batch write) names
    # the deleted batch; remaining declared limits are the
    # pre-anchor tail and whole-database rewrite without external
    # publication.
    assert result["ok"] is False
    assert "tail_batch_deleted:2" in result["problems"]
    assert result["tail_anchored"] is True
    assert any("pre_anchor_tail" in item
               for item in result["limitations"])


def test_two_writers_same_scope_no_race_loss(writer):
    import threading
    other = EventLogShadowWriter(writer._session_factory, enabled=True)
    errors = []

    def run(w, ids):
        try:
            w.write_events(events([tick(i) for i in ids]))
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(writer, range(1, 51))),
               threading.Thread(target=run, args=(other, range(25, 76)))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    session = writer._session_factory()
    assert session.query(MarketEventLog).count() == 75
    assert writer.verify_chain(SCOPE)["ok"]


def test_two_writers_postgresql_advisory_lock():
    pgserver = pytest.importorskip("pgserver")
    import tempfile
    import threading
    root = tempfile.mkdtemp(prefix="cg-eventlog-pg-", dir="/tmp")
    server = pgserver.get_server(root, cleanup_mode="stop")
    try:
        engine = create_engine(server.get_uri())
        Base.metadata.create_all(
            engine, tables=[EvaluationCheckpoint.__table__,
                        EvaluationIntervalDeposit.__table__,
                        EvaluationResult.__table__,
                        MarketEventLog.__table__,
                            MarketEventBatchHead.__table__,
          MarketEventLogAnchor.__table__, PathProgressCheckpoint.__table__,
                        MarketEventReceipt.__table__,
                        EvidenceManifest.__table__])
        factory = sessionmaker(bind=engine, expire_on_commit=False)
        writers = [EventLogShadowWriter(factory, enabled=True),
                   EventLogShadowWriter(factory, enabled=True)]
        errors = []

        def run(w, ids):
            try:
                w.write_events(events([tick(i) for i in ids]))
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(
                       target=run, args=(writers[0], range(1, 101))),
                   threading.Thread(
                       target=run, args=(writers[1], range(50, 151)))]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert errors == []
        session = factory()
        assert session.query(MarketEventLog).count() == 150
        assert writers[0].verify_chain(SCOPE)["ok"]
        session.close()
        engine.dispose()
    finally:
        server.cleanup()


def test_model_server_defaults_match_migration():
    # CI fresh-postgres-migration compares ORM metadata with the
    # migrated schema: the migration's three server defaults must be
    # declared on the model too, or the diff gate fails on exactly
    # these columns (proven 2026-12-31 on real PostgreSQL).
    def server_default(table, column):
        default = table.c[column].server_default
        return None if default is None else str(default.arg)

    assert server_default(MarketEventLog.__table__,
                          "sequence_state") == "point"
    assert server_default(MarketEventLog.__table__, "window_n") == "1"
    assert server_default(MarketEventBatchHead.__table__,
                          "prev_fingerprint") == ""


def test_enabled_provider_failure_is_named_not_silent(writer, caplog):
    def broken_provider():
        raise RuntimeError("env unreadable")

    failing = EventLogShadowWriter(
        writer._session_factory, enabled_provider=broken_provider)
    with caplog.at_level("WARNING"):
        assert failing.enabled is False
        assert failing.enabled is False
    # report() itself reads enabled once more: third counted failure.
    assert failing.report()["enabled_provider_failures"] == 3
    warnings = [r for r in caplog.records
                if "enabled_provider failed" in r.getMessage()]
    assert len(warnings) == 1  # first of the streak only, no spam


def test_single_alembic_head_in_tree():
    import ast
    import glob
    revisions, downs = {}, set()
    for path in glob.glob("alembic/versions/*.py"):
        tree = ast.parse(open(path).read())
        values = {}
        for node in tree.body:
            if isinstance(node, ast.Assign) and len(node.targets) == 1 \
                    and isinstance(node.targets[0], ast.Name) \
                    and node.targets[0].id in ("revision", "down_revision"):
                try:
                    values[node.targets[0].id] = ast.literal_eval(node.value)
                except Exception:
                    pass
        if "revision" in values:
            revisions[values["revision"]] = path
            down = values.get("down_revision")
            if isinstance(down, (list, tuple)):
                downs.update(down)
            elif down:
                downs.add(down)
    heads = [r for r in revisions if r not in downs]
    assert heads == ["20261231_progress_checkpoints"]


def test_events_ordered_by_agg_id_and_gap_named(writer):
    # Arrival order is not evidence order: positions follow agg_id,
    # and a missing id between batches is a named owner-visible gap.
    writer.write_events(events([tick(3), tick(1), tick(2)]))
    session = writer._session_factory()
    rows = session.query(MarketEventLog).order_by(
        MarketEventLog.position).all()
    assert [r.agg_id for r in rows] == [1, 2, 3]
    writer.write_events(events([tick(5)]))  # 4 missing
    report = writer.report()
    assert report["sequence_gaps"] == 1
    assert report["degraded_scopes"]
    # report() never verifies on the caller's thread (2026-12-31
    # slowness: it parked the API loop re-hashing the whole log);
    # it starts the bounded background verifier, and one explicit
    # verification cycle surfaces the tampering in the report.
    row = session.query(MarketEventLog).filter_by(agg_id=5).one()
    row.price = "999"
    session.commit()
    writer.run_chain_verification_once()
    report = writer.report()
    assert report["chain_problems"]


def test_late_refill_clears_gap_marker(writer):
    writer.write_events(events([tick(1), tick(2), tick(3)]))
    writer.write_events(events([tick(5)]))  # 4 missing: open gap
    report = writer.report()
    assert report["sequence_gaps"] == 1
    assert report["open_gaps"] == {"binance:Futures:BTCUSDT": [[4, 4]]}
    assert report["degraded_scopes"]
    # Late refill of the missing id, in a later batch below the head.
    writer.write_events(events([tick(4, replay=True)]))
    report = writer.report()
    assert report["sequence_gaps"] == 0
    assert report["open_gaps"] == {}
    assert report["late_refills"] == 1
    assert report["degraded_scopes"] == []
    result = writer.verify_chain(SCOPE)
    assert result["ok"]
    assert result["out_of_order_batches"] == [3]


def test_out_of_order_overlapping_batch_rejected(writer):
    writer.write_events(events([tick(i) for i in range(1, 6)]))
    # A window covering 4..6 overlaps covered 4..5: the window alone
    # is rejected and named owner-visible; nothing of it lands.
    # Rejection must not raise: flush_once retains a raised batch
    # whole, so one overlapping replay window poisoned every later
    # flush with the same ValueError and stopped the log writing
    # at all (live, 2026-12-31).
    window = event_from_payload(
        {"symbol": "BTCUSDT", "market": "Futures", "price": 49735.0,
         "venue_ts": 1798670000006, "agg_id": 6, "window": 3,
         "low": 1.0, "high": 2.0, "venue_ts_end": 1798670000006},
        market="Futures", receive_time_ms=1)
    assert writer.write_events([window]) == 0
    session = writer._session_factory()
    assert session.query(MarketEventLog).count() == 5
    assert session.query(MarketEventBatchHead).count() == 1
    report = writer.report()
    assert report["out_of_order_rejected"] == 1
    assert report["degraded_scopes"]
    assert writer.verify_chain(SCOPE)["ok"]


def test_overlapping_window_does_not_poison_later_writes(writer):
    # Live shape: covered live ticks, then one flush carrying a
    # replay window overlapping them plus newer live ticks.  The
    # window is rejected alone, the newer ticks land in the same
    # flush, and the next flush writes normally (no retained
    # poison batch retrying forever).
    writer.write_events(events([tick(i) for i in range(1, 6)]))
    window = event_from_payload(
        {"symbol": "BTCUSDT", "market": "Futures", "price": 49735.0,
         "venue_ts": 1798670000006, "agg_id": 6, "window": 3,
         "low": 1.0, "high": 2.0, "venue_ts_end": 1798670000006},
        market="Futures", receive_time_ms=1)
    assert writer.write_events([window] + events([tick(7), tick(8)])) == 2
    assert writer.write_events(events([tick(9)])) == 1
    session = writer._session_factory()
    assert [r.agg_id for r in session.query(MarketEventLog)
            .order_by(MarketEventLog.agg_id).all()] == [1, 2, 3, 4, 5, 7, 8, 9]
    report = writer.report()
    assert report["out_of_order_rejected"] == 1
    # Id 6 was only inside the rejected window: a named open gap,
    # never silently covered.
    assert report["open_gaps"] == {"binance:Futures:BTCUSDT": [[6, 6]]}
    assert writer.verify_chain(SCOPE)["ok"]


def test_window_and_tick_same_batch_exact_tick_wins(writer):
    # A folded window and an exact tick it covers in one flush:
    # the tick lands, the window is rejected alone, no overlapping
    # intervals are written.
    window = event_from_payload(
        {"symbol": "BTCUSDT", "market": "Futures", "price": 49735.0,
         "venue_ts": 1798670000003, "agg_id": 3, "window": 3,
         "low": 1.0, "high": 2.0, "venue_ts_end": 1798670000003},
        market="Futures", receive_time_ms=1)
    assert writer.write_events([window] + events([tick(2)])) == 1
    session = writer._session_factory()
    assert [r.agg_id for r in session.query(MarketEventLog).all()] == [2]
    assert writer.report()["out_of_order_rejected"] == 1
    assert writer.verify_chain(SCOPE)["ok"]


def test_rejected_counter_exact_after_commit_failure_retry(writer):
    # Reviewer blocker: a commit failure rolls the transaction back
    # and flush_once retries the retained batch; counters bumped
    # before commit counted the same rejected window twice.
    writer.write_events(events([tick(i) for i in range(1, 6)]))
    window = event_from_payload(
        {"symbol": "BTCUSDT", "market": "Futures", "price": 49735.0,
         "venue_ts": 1798670000006, "agg_id": 6, "window": 3,
         "low": 1.0, "high": 2.0, "venue_ts_end": 1798670000006},
        market="Futures", receive_time_ms=1)
    batch = [window] + events([tick(7)])
    real_factory = writer._session_factory
    state = {"fail": True}

    class FlakySession:
        def __init__(self, inner):
            self._inner = inner

        def __getattr__(self, name):
            return getattr(self._inner, name)

        def commit(self):
            if state["fail"]:
                state["fail"] = False
                raise RuntimeError("commit failed")
            return self._inner.commit()

    writer._session_factory = lambda: FlakySession(real_factory())
    with pytest.raises(RuntimeError):
        writer.write_events(batch)
    assert writer.report()["out_of_order_rejected"] == 0
    assert writer.write_events(batch) == 1
    assert writer.report()["out_of_order_rejected"] == 1
