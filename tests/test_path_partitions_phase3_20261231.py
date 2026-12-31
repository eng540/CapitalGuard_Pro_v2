"""Architecture phase 3: path partitioning platform x market x symbol.

Isolation, worker crash, redistribution, quarantine, saturation and
the governing-platform witness rule, plus the PriceStreamer wiring.
"""
import asyncio

import pytest

from capitalguard.infrastructure.sched.path_partitions import (
    PathKey, PathPartitionSupervisor, path_key_for)


def tick(symbol="BTCUSDT", market="Futures", agg_id=1, **extra):
    return {"symbol": symbol, "market": market, "price": 100.0,
            "agg_id": agg_id, **extra}


async def drain(queue, count, timeout=2.0):
    out = []
    for _ in range(count):
        out.append(await asyncio.wait_for(queue.get(), timeout))
        queue.task_done()
    return out


class FlakySink(asyncio.Queue):
    """Sink whose put raises for chosen symbols while armed."""

    def __init__(self, maxsize=0):
        super().__init__(maxsize=maxsize)
        self.fail_symbols = set()
        self.failures = 0

    async def put(self, item):
        if isinstance(item, dict) \
                and item.get("symbol") in self.fail_symbols:
            self.failures += 1
            raise RuntimeError("sink boom")
        await super().put(item)


def test_path_key_is_platform_market_symbol():
    key = path_key_for(tick(platform="Binance", market="Spot"))
    assert key == PathKey("binance", "Spot", "BTCUSDT")
    assert str(key) == "binance:Spot:BTCUSDT"
    assert key.legacy_key == "BTCUSDT:Spot"
    assert path_key_for({"market": "Futures"}) is None
    assert path_key_for(tick(), source_market="Spot").market == "Futures"


@pytest.mark.asyncio
async def test_uncongested_delivery_is_immediate_and_ordered():
    sink = asyncio.Queue(maxsize=10)
    sup = PathPartitionSupervisor(sink)
    assert sup.offer(tick(agg_id=1)) == "delivered_now"
    assert sup.offer(tick(agg_id=2)) == "delivered_now"
    got = await drain(sink, 2)
    assert [p["agg_id"] for p in got] == [1, 2]
    sup.stop()


@pytest.mark.asyncio
async def test_one_symbol_backlog_does_not_block_other_symbol_offer():
    sink = asyncio.Queue(maxsize=1)
    sink.put_nowait(tick(symbol="SOLUSDT", agg_id=0))  # router full
    resyncs = []
    sup = PathPartitionSupervisor(
        sink, max_queue_per_path=2,
        resync_requester=lambda k, a: resyncs.append((str(k), a)) or True)
    # BTC saturates its own partition: named drop + degrade + resync.
    assert sup.offer(tick(agg_id=1)) == "queued"
    assert sup.offer(tick(agg_id=2)) == "queued"
    assert sup.offer(tick(agg_id=3)) == "dropped_saturation"
    # ETH offers are untouched by BTC saturation.
    assert sup.offer(tick(symbol="ETHUSDT", agg_id=1)) == "queued"
    assert sup.offer(tick(symbol="ETHUSDT", agg_id=2)) == "queued"
    report = sup.report()
    assert report["degraded_paths"] == ["binance:Futures:BTCUSDT"]
    assert resyncs == [("binance:Futures:BTCUSDT", 3)]
    # Drain: per-path FIFO order preserved for both symbols.
    got = await drain(sink, 5)
    assert [p["agg_id"] for p in got if p["symbol"] == "BTCUSDT"] == [1, 2]
    assert [p["agg_id"] for p in got if p["symbol"] == "ETHUSDT"] == [1, 2]
    sup.stop()


@pytest.mark.asyncio
async def test_replay_overflow_refused_with_resync_control_still_passes():
    sink = asyncio.Queue(maxsize=1)
    sink.put_nowait(tick(symbol="SOLUSDT", agg_id=0))
    resyncs = []
    sup = PathPartitionSupervisor(
        sink, max_queue_per_path=1,
        resync_requester=lambda k, a: resyncs.append(a) or True)
    assert sup.offer(tick(agg_id=10, replay=True)) == "queued"
    assert sup.offer(tick(agg_id=11, replay=True)) \
        == "refused_replay_overflow"
    assert resyncs == [11]  # re-fetch covers the refused interval
    # Control delimiting the cycle is accepted beyond the tick bound,
    # in FIFO order behind the queued replay.
    assert sup.offer({"control": "resync_done", "symbol": "BTCUSDT",
                      "market": "Futures"}) == "control_queued"
    got = await drain(sink, 3)
    assert got[1]["agg_id"] == 10
    assert got[2]["control"] == "resync_done"
    # Ordered cycle completion lifts the partition degradation.
    assert sup.report()["degraded_paths"] == []
    sup.stop()


@pytest.mark.asyncio
async def test_forwarder_crash_redistributes_path_others_continue():
    sink = FlakySink()
    resyncs = []
    sup = PathPartitionSupervisor(
        sink, restart_backoff_seconds=0.01,
        resync_requester=lambda k, a: resyncs.append((str(k), a)) or True)
    sink.put_nowait(tick(symbol="SOLUSDT", agg_id=0))
    sink._maxsize = 1  # congest: payloads queue in partitions
    assert sup.offer(tick(agg_id=1)) == "queued"
    assert sup.offer(tick(agg_id=2)) == "queued"
    assert sup.offer(tick(symbol="ETHUSDT", agg_id=1)) == "queued"
    sink.fail_symbols.add("BTCUSDT")
    sink._maxsize = 0  # router drains again; BTC forwarder will crash
    got = [await asyncio.wait_for(sink.get(), 2)]
    sink.task_done()
    # ETH delivered while BTC's forwarder crashed and redistributed.
    got += await drain(sink, 1)
    assert any(p["symbol"] == "ETHUSDT" for p in got)
    report = sup.report()["paths"]["binance:Futures:BTCUSDT"]
    assert report["crashes"] >= 1
    assert report["degraded"] is True
    assert resyncs and resyncs[0][1] == 1  # in-flight not acked
    # Heal the sink: queued BTC payloads deliver in FIFO order from
    # the replacement forwarder (agg 1 was the crashed in-flight,
    # covered by the resync request, never silently acked).
    sink.fail_symbols.clear()
    got = await drain(sink, 1)
    assert got[0]["symbol"] == "BTCUSDT" and got[0]["agg_id"] == 2
    sup.stop()


@pytest.mark.asyncio
async def test_repeated_crashes_quarantine_one_path_only():
    sink = FlakySink()
    sup = PathPartitionSupervisor(
        sink, crash_cap=2, quarantine_seconds=0.2,
        restart_backoff_seconds=0.01,
        resync_requester=lambda k, a: True)
    sink.put_nowait(tick(symbol="SOLUSDT", agg_id=0))
    sink._maxsize = 1
    sup.offer(tick(agg_id=1))
    sup.offer(tick(agg_id=2))
    sup.offer(tick(agg_id=3))
    sink.fail_symbols.add("BTCUSDT")
    sink._maxsize = 0
    await drain(sink, 1)  # SOL; BTC forwarder crashes twice -> quarantine
    for _ in range(100):
        if sup.report()["paths"]["binance:Futures:BTCUSDT"]["quarantined"]:
            break
        await asyncio.sleep(0.01)
    report = sup.report()["paths"]["binance:Futures:BTCUSDT"]
    assert report["quarantined"] is True
    assert report["crashes"] >= 2
    # Offers refused by name while quarantined; ETH flows immediately.
    assert sup.offer(tick(agg_id=4)) == "refused_quarantined"
    assert sup.offer(tick(symbol="ETHUSDT", agg_id=1)) == "delivered_now"
    got = await drain(sink, 1)
    assert got[0]["symbol"] == "ETHUSDT"
    # After cooldown the path redistributes and its queue drains.
    sink.fail_symbols.clear()
    got = await drain(sink, 1, timeout=3.0)
    assert got[0]["symbol"] == "BTCUSDT"
    sup.stop()


@pytest.mark.asyncio
async def test_other_platform_is_witness_never_evaluated():
    sink = asyncio.Queue(maxsize=10)
    sup = PathPartitionSupervisor(sink, governing_platform="binance")
    assert sup.offer(tick(platform="bybit", agg_id=1)) == "witness_held"
    assert sup.offer(tick(platform="binance", agg_id=1)) == "delivered_now"
    # Same symbol, Spot vs Futures: separate partitions.
    assert sup.offer(tick(market="Spot", agg_id=1)) == "delivered_now"
    got = await drain(sink, 2)
    assert [p["market"] for p in got] == ["Futures", "Spot"]
    paths = sup.report()["paths"]
    assert paths["bybit:Futures:BTCUSDT"]["witness_held"] == 1
    assert paths["binance:Futures:BTCUSDT"]["delivered"] == 1
    assert paths["binance:Spot:BTCUSDT"]["delivered"] == 1
    sup.stop()


@pytest.mark.asyncio
async def test_global_byte_bound_is_hard():
    sink = asyncio.Queue(maxsize=1)
    sink.put_nowait(tick(symbol="SOLUSDT", agg_id=0))
    sup = PathPartitionSupervisor(
        sink, max_queue_per_path=1000, max_bytes_per_path=10 ** 9,
        max_total_bytes=2000, resync_requester=lambda k, a: True)
    dispositions = [sup.offer(tick(symbol=f"S{i}USDT", agg_id=1))
                    for i in range(50)]
    assert "dropped_saturation" in dispositions
    assert sup.report()["total_queued_bytes"] <= 2000
    sup.stop()


@pytest.mark.asyncio
async def test_stale_forwarder_generation_exits():
    sink = asyncio.Queue(maxsize=1)
    sink.put_nowait(tick(symbol="SOLUSDT", agg_id=0))
    sup = PathPartitionSupervisor(sink)
    sup.offer(tick(agg_id=1))
    part = sup._partitions[PathKey("binance", "Futures", "BTCUSDT")]
    stale = asyncio.create_task(sup._forward_loop(part, part.generation))
    part.generation += 1  # ownership moved to a newer forwarder
    current = asyncio.create_task(
        sup._forward_loop(part, part.generation))
    part.forwarder = current
    await asyncio.wait_for(stale, 2)  # exits, delivers nothing
    assert sink.qsize() == 1
    got = await drain(sink, 2)
    assert got[1]["agg_id"] == 1  # current generation delivered it once
    sup.stop()


@pytest.mark.asyncio
async def test_streamer_delivery_never_blocks_on_full_router_queue():
    from capitalguard.infrastructure.sched.price_streamer import PriceStreamer
    queue = asyncio.Queue(maxsize=1)
    queue.put_nowait(tick(symbol="SOLUSDT", agg_id=0))
    streamer = PriceStreamer.__new__(PriceStreamer)
    streamer.price_queue = queue
    streamer.plan_evidence = None
    streamer.client = None
    streamer.spot_client = None
    streamer.spot_enabled = False
    streamer._subscribed_symbols = set()
    streamer._subscribed_spot = set()
    streamer.event_log_shadow = None
    from capitalguard.infrastructure.market.card_quotes import StreamCardQuotes
    streamer.card_quotes = StreamCardQuotes()
    streamer.path_partitions = PathPartitionSupervisor(
        queue, resync_requester=lambda k, a: True)
    # Full router queue: the venue callback returns promptly and the
    # payload waits in its own path partition.
    await asyncio.wait_for(
        streamer._handle_price(
            {"symbol": "BTCUSDT", "market": "Futures", "price": 100.0,
             "agg_id": 7}, source_market="Futures"), 1.0)
    # Let the path forwarder run: it pops the payload into in-flight
    # and blocks on the full router queue there, never in the venue
    # callback.  Whether it has run yet is scheduling-dependent, so
    # wait for that state instead of asserting the transient queued
    # count (queued=1 before the forwarder runs, queued=0 with
    # inflight after -- the payload is held by its path either way).
    for _ in range(100):
        path = streamer.feed_diagnostics()["path_partitions"]["paths"][
            "binance:Futures:BTCUSDT"]
        if path["inflight"]:
            break
        await asyncio.sleep(0)
    assert path["inflight"] is True
    assert path["queued"] == 0
    assert path["queued"] + int(path["inflight"]) == 1
    got = await drain(queue, 2)
    assert got[1]["symbol"] == "BTCUSDT"
    assert got[1]["agg_id"] == 7
    streamer.path_partitions.stop()


@pytest.mark.asyncio
async def test_saturation_resync_works_when_agg_id_equals_last():
    """The dropped tick is the newest the transport emitted, so its
    agg_id equals the client watermark; recovery must still start
    (request_resync lowers the watermark to just before it)."""
    from capitalguard.infrastructure.market.ws_client import BinanceWSClient
    from capitalguard.infrastructure.sched.price_streamer import PriceStreamer
    client = BinanceWSClient.__new__(BinanceWSClient)
    client._removed_symbols = set()
    client._last_agg_id = {"BTCUSDT": 50}
    client._gap_start_mono = {}
    client._start_resync = lambda symbol: "launched"
    streamer = PriceStreamer.__new__(PriceStreamer)
    streamer.client_for_market = lambda market: client
    key = PathKey("binance", "Futures", "BTCUSDT")
    assert streamer._partition_resync(key, 50) is True
    assert client._last_agg_id["BTCUSDT"] == 49


@pytest.mark.asyncio
async def test_inflight_counts_against_path_and_global_bounds():
    sink = asyncio.Queue(maxsize=1)
    sink.put_nowait(tick(symbol="SOLUSDT", agg_id=0))  # router full
    sup = PathPartitionSupervisor(
        sink, max_queue_per_path=1, resync_requester=lambda k, a: True)
    assert sup.offer(tick(agg_id=1)) == "queued"
    for _ in range(100):
        if sup.report()["paths"]["binance:Futures:BTCUSDT"]["inflight"]:
            break
        await asyncio.sleep(0.01)
    report = sup.report()
    path = report["paths"]["binance:Futures:BTCUSDT"]
    assert path["inflight"] is True
    # The in-flight payload is still held memory: it counts in the
    # per-path and global byte accounting, not excluded from both.
    assert path["inflight_bytes"] > 0
    assert report["total_queued_bytes"] >= path["inflight_bytes"]
    assert report["total_inflight_bytes"] == path["inflight_bytes"]
    # And against the per-path count bound: a second tick saturates.
    assert sup.offer(tick(agg_id=2)) == "dropped_saturation"
    got = await drain(sink, 2)
    assert got[1]["agg_id"] == 1
    sup.stop()


@pytest.mark.asyncio
async def test_supervisor_restarts_forwarder_that_exited_with_leftovers():
    sink = asyncio.Queue(maxsize=1)
    sink.put_nowait(tick(symbol="SOLUSDT", agg_id=0))  # router full
    sup = PathPartitionSupervisor(
        sink, restart_backoff_seconds=0.01,
        resync_requester=lambda k, a: True)
    assert sup.offer(tick(agg_id=1)) == "queued"
    assert sup.offer(tick(agg_id=2)) == "queued"
    part = sup._partitions[PathKey("binance", "Futures", "BTCUSDT")]
    for _ in range(100):
        if part.inflight is not None:
            break
        await asyncio.sleep(0.01)
    # The worker exits (cancelled) with payloads still in its FIFO;
    # no new offer arrives to revive it.
    exited = part.forwarder
    exited.cancel()
    await asyncio.sleep(0.05)
    assert exited.done()
    # Router drains: the supervisor's replacement forwarder must
    # deliver the leftovers in order without any new offer.
    got = await drain(sink, 3, timeout=3.0)
    assert [p["agg_id"] for p in got[1:]] == [1, 2]
    assert sup.report()["paths"]["binance:Futures:BTCUSDT"]["restarts"] >= 1
    sup.stop()
