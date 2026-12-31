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
    MarketEventBatchHead, MarketEventLog)

SCOPE = ("binance", "Futures", "BTCUSDT")


@pytest.fixture()
def writer(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'eventlog.sqlite'}")
    Base.metadata.create_all(
        engine, tables=[MarketEventLog.__table__,
                        MarketEventBatchHead.__table__])
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    return EventLogShadowWriter(factory, max_queue=10, batch_size=5)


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
    again = EventLogShadowWriter(writer._session_factory)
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
