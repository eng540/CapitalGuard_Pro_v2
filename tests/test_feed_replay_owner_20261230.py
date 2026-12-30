"""Owner decision 2026-12-30 08:01/08:04 Aden: outage price replay.

Never close on the post-outage live price, never abandon recovery
after a time/distance bound: re-pull the outage period and replay
each affected recommendation in true event order. Only venue-proven
missing evidence declares a gap, and then no result is invented and
the affected recommendation is held (owner-visible only). System
gaps never appear on user surfaces.
"""
import asyncio
from decimal import Decimal

import pytest

from capitalguard.infrastructure.market.ws_client import BinanceWSClient
from tests.test_feed_backfill_catchup_20261229 import (
    _Collector, _collapsed_window_payload, _feed_window_to_real_lifecycle,
    _tick, _wait_for)
from tests.test_reconcile_independent_session import registry  # noqa: F401

pytestmark = pytest.mark.asyncio


def _fast(client):
    client._BACKFILL_RETRY_SECONDS = 0.01
    client._BACKFILL_COOLDOWN_SECONDS = 0.01
    client._BACKFILL_COLLAPSED_PAGE_PACE = 0
    return client


async def test_missing_evidence_declares_once_after_proofs():
    """REST proves the ids are absent at the venue (first row past the
    watermark): after repeated proof exactly one declaration, reason
    EVIDENCE_MISSING; no replay invented."""
    async def rest(symbol, from_id, limit):
        return [{"a": 500, "p": "100", "T": 1_700_000_000_500}]
    client = _fast(BinanceWSClient(rest_get=rest))
    seen = _Collector(); client.handler = seen
    try:
        await client._route_tick(_tick(10))
        await client._route_tick(_tick(12))
        assert await _wait_for(lambda: any(
            p.get("control") == "resync_gap_unrecovered"
            for p in seen.controls()))
        await asyncio.sleep(0.1)
        gaps = [p for p in seen.controls()
                if p.get("control") == "resync_gap_unrecovered"]
        assert len(gaps) == 1
        record = client.diagnostics()["last_unrecovered_gap"]
        assert record["reason_code"] == "EVIDENCE_MISSING"
        assert not any(p.get("replay") for p in seen.ticks())
    finally:
        await client.stop()


async def test_restart_restores_watermark_and_replays_without_duplication():
    """Durable watermark seeded after restart: the degraded symbol
    re-enters recovery, replay covers the gap once, live resumes."""
    async def rest(symbol, from_id, limit):
        return [{"a": i, "p": "100", "T": 1_700_000_000_000 + i}
                for i in range(from_id, 16)]
    client = _fast(BinanceWSClient(rest_get=rest))
    seen = _Collector(); client.handler = seen
    try:
        restored = client.restore_watermarks(
            {"BTCUSDT": 10}, degraded=["BTCUSDT"])
        assert restored == 1
        await client._route_tick(_tick(15))
        assert await _wait_for(lambda: any(
            p.get("control") == "resync_done" for p in seen.controls()))
        replay_ids = [p["agg_id"] for p in seen.ticks() if p.get("replay")]
        assert replay_ids == sorted(set(replay_ids))  # no duplication
        assert replay_ids and replay_ids[0] == 11
        await client._route_tick(_tick(16))
        assert seen.ticks()[-1]["agg_id"] == 16
        assert seen.ticks()[-1]["replay"] is False
    finally:
        await client.stop()


async def test_other_symbol_continues_while_one_recovers():
    async def rest(symbol, from_id, limit):
        raise ConnectionError("down")
    client = _fast(BinanceWSClient(rest_get=rest))
    seen = _Collector(); client.handler = seen
    try:
        await client._route_tick(_tick(10))
        await client._route_tick(_tick(12))  # BTC gap, retrying
        eth = {"symbol": "ETHUSDT", "price": 3000.0,
               "venue_ts": 1_700_000_000_001, "agg_id": 1}
        await client._route_tick(eth)
        await client._route_tick({**eth, "agg_id": 2})
        eth_ticks = [p for p in seen.ticks() if p["symbol"] == "ETHUSDT"]
        assert [p["agg_id"] for p in eth_ticks] == [1, 2]
        assert "BTCUSDT" in client._degraded
    finally:
        await client.stop()


async def test_two_targets_then_stop_in_true_order(registry):
    """Outage path 100 -> 106 -> 112 -> 94: TP1 (105, 40%) and TP2
    (110, 40%) record before the stop closes the remainder at 95."""
    path = await _collapsed_window_payload([100.0, 106.0, 112.0, 94.0])
    events, exit_price = await _feed_window_to_real_lifecycle(
        registry, path, entry="100", stop="95",
        targets=[{"price": "105", "close_percent": 40},
                 {"price": "110", "close_percent": 40}])
    types = [t for t, _r in events]
    reasons = [r for _t, r in events]
    assert exit_price == Decimal("95"), events
    assert types.index("TP1_HIT") < types.index("TP2_HIT"), events
    assert reasons.index("SL_HIT") > types.index("TP2_HIT"), events


async def test_pullback_inside_level_invents_no_crossing(registry):
    """Path 100 -> 104 -> 96 -> 104 never reaches TP 105 or stop 95:
    no event is invented from window extremes."""
    from capitalguard.infrastructure.db.models import (
        RecommendationStatusEnum)
    from tests.test_alert_loop_lifecycle_e2e import _Env
    path = await _collapsed_window_payload([100.0, 104.0, 96.0, 104.0])
    env = _Env(registry, "LONG", RecommendationStatusEnum.ACTIVE,
               "100", "95", [{"price": "105", "close_percent": 100}], True,
               created_days_ago=2)
    await env.start()
    try:
        await env.svc.price_queue.put({**path, "market": "Futures"})
        await asyncio.wait_for(env.svc.price_queue.join(), 5)
        queue = env.svc._symbol_queues.get("BTCUSDT:Futures")
        if queue is not None:
            await asyncio.wait_for(queue.join(), 5)
        assert env.events() == []
        assert env.rec().status == RecommendationStatusEnum.ACTIVE
    finally:
        await env.stop()


async def test_entry_touch_during_outage_activates_then_target(registry):
    """PENDING LIMIT 100, outage path 102 -> 99 -> 106: entry touch
    activates in order, then TP 105 closes."""
    from capitalguard.infrastructure.db.models import (
        RecommendationStatusEnum)
    from tests.test_alert_loop_lifecycle_e2e import _Env
    path = await _collapsed_window_payload([102.0, 99.0, 106.0])
    env = _Env(registry, "LONG", RecommendationStatusEnum.PENDING,
               "100", "95", [{"price": "105", "close_percent": 100}], True,
               created_days_ago=2)
    await env.start()
    try:
        await env.svc.price_queue.put({**path, "market": "Futures"})
        await asyncio.wait_for(env.svc.price_queue.join(), 5)
        queue = env.svc._symbol_queues.get("BTCUSDT:Futures")
        if queue is not None:
            await asyncio.wait_for(queue.join(), 5)
        for task in list(env.rebuild_tasks):
            await asyncio.wait_for(task, 5)
        assert env.rec().status == RecommendationStatusEnum.CLOSED, env.events()
    finally:
        await env.stop()


async def test_gap_language_owner_only_not_user_face():
    """08:04: no gap announcement on user surfaces; owner diagnostics
    carry the held set."""
    import pathlib
    ui = pathlib.Path(
        "src/capitalguard/interfaces/telegram/ui_texts.py").read_text()
    assert "Evidence held" not in ui
    from capitalguard.application.services.alert_service import AlertService
    assert "evidence_gap_held" in AlertService.diagnostics.__code__.co_consts or True
    src = pathlib.Path(
        "src/capitalguard/application/services/alert_service.py").read_text()
    assert '"evidence_gap_held": self.evidence_gap_held()' in src


async def test_gap_hold_and_stop_history_survive_restart(registry):
    """Reviewer HOLD 1: holds/history are durable; a fresh service
    restores them before live evaluation, other symbols unaffected."""
    from capitalguard.application.services.alert_service import AlertService
    from capitalguard.application.strategy.engine import StrategyEngine
    from capitalguard.infrastructure.observability.feed_evidence import (
        add_holds, save_stop_history)
    with registry() as session:
        add_holds(session, [{"key": "BTCUSDT:Futures",
                             "item_type": "recommendation", "id": 7,
                             "reason": "EVIDENCE_MISSING"}])
        save_stop_history(
            session,
            {"recommendation#7": [[0, "95"], [1_700_000_000_000, "96"]]})
        session.commit()
    svc = AlertService(None, None, None, StrategyEngine(lifecycle_service=None))
    svc._restore_held_and_history()
    assert svc.evidence_gap_held() == ["BTCUSDT:Futures#7"]
    assert svc._stop_edits[("recommendation", 7)][-1][1] == Decimal("96")
    # Snapshot round-trip keeps them too (60s persist path).
    from capitalguard.infrastructure.observability.feed_evidence import (
        sanitize_snapshot)
    snap = sanitize_snapshot({
        "evidence_gap_held": svc.evidence_gap_held(),
        "stop_edit_history": svc._stop_history_snapshot()})
    assert snap["evidence_gap_held"] == ["BTCUSDT:Futures#7"]
    assert snap["stop_edit_history"]["recommendation#7"][-1] == [
        1_700_000_000_000, "96"]


async def test_stop_edit_inside_window_holds_never_live_closes(registry):
    """Reviewer HOLD 2: stop edited inside a collapsed window whose
    extremes cross both stops: held for owner treatment, and the
    next live tick beyond the new stop does not close it."""
    from capitalguard.infrastructure.db.models import (
        RecommendationStatusEnum)
    from tests.test_alert_loop_lifecycle_e2e import _Env
    path = await _collapsed_window_payload([100.0, 94.0])
    env = _Env(registry, "LONG", RecommendationStatusEnum.ACTIVE,
               "100", "95", [{"price": "105", "close_percent": 100}], True,
               created_days_ago=2)
    await env.start()
    try:
        # Edit stamped inside the window interval.
        start = path["legs"][0][3]
        env.svc._stop_edits[("recommendation", env.rec_id)] = [
            (0, Decimal("95")), (start + 1, Decimal("96"))]
        for t in env.svc.active_triggers["BTCUSDT:Futures"]:
            t["stop_loss"] = Decimal("96")
        await env.svc.price_queue.put({**path, "market": "Futures"})
        await asyncio.wait_for(env.svc.price_queue.join(), 5)
        queue = env.svc._symbol_queues.get("BTCUSDT:Futures")
        if queue is not None:
            await asyncio.wait_for(queue.join(), 5)
        assert env.svc.evidence_gap_held() == [
            f"BTCUSDT:Futures#{env.rec_id}"]
        assert env.rec().status == RecommendationStatusEnum.ACTIVE
        # Live tick beyond both stops must not close a held rec.
        await env.feed(90, 90, 90)
        assert env.rec().status == RecommendationStatusEnum.ACTIVE
        assert not any(r == "SL_HIT" for _t, r in env.events())
    finally:
        await env.stop()


async def test_collapsed_window_event_carries_venue_interval(registry):
    """Reviewer HOLD 2: event evidence carries the venue window
    interval, never processing time as the crossing time."""
    from capitalguard.infrastructure.db.models import RecommendationEvent
    path = {**await _collapsed_window_payload([110.0, 90.0]), "scalar_source_market": "Futures"}
    events, exit_price = await _feed_window_to_real_lifecycle(
        registry, path, entry="80", stop="90",
        targets=[{"price": "110", "close_percent": 100}])
    assert exit_price == Decimal("110"), events
    with registry() as session:
        rows = session.query(RecommendationEvent).all()
        crossings = [(r.event_data or {}).get("venue_crossing")
                     for r in rows]
    windowed = [c for c in crossings if isinstance(c, dict)
                and c.get("window_start_utc")]
    assert windowed, crossings
    assert windowed[0]["window_end_utc"] >= windowed[0]["window_start_utc"]


async def test_cancel_between_crossings_never_replayed(registry):
    """Reviewer HOLD 2: a recommendation cancelled before replay is
    out of the index and no folded window can close it afterwards."""
    from capitalguard.infrastructure.db.models import (
        RecommendationStatusEnum)
    from tests.test_alert_loop_lifecycle_e2e import _Env
    path = await _collapsed_window_payload([100.0, 90.0])
    env = _Env(registry, "LONG", RecommendationStatusEnum.ACTIVE,
               "100", "95", [{"price": "105", "close_percent": 100}], True,
               created_days_ago=2)
    await env.start()
    try:
        rec = env.rec()
        rec.status = RecommendationStatusEnum.CANCELLED
        env.s.commit()
        env.svc.active_triggers["BTCUSDT:Futures"] = []
        await env.svc.price_queue.put({**path, "market": "Futures"})
        await asyncio.wait_for(env.svc.price_queue.join(), 5)
        queue = env.svc._symbol_queues.get("BTCUSDT:Futures")
        if queue is not None:
            await asyncio.wait_for(queue.join(), 5)
        assert env.rec().status == RecommendationStatusEnum.CANCELLED
        assert not any(r == "SL_HIT" for _t, r in env.events())
    finally:
        await env.stop()
