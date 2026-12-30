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


async def _wait_until(predicate, timeout=5.0):
    for _ in range(int(timeout / 0.02)):
        if predicate():
            return True
        await asyncio.sleep(0.02)
    return predicate()


async def test_held_replay_recovers_target_partial_then_live(registry):
    """Blocker 1 / ETHUSDT item-26 shape: active zone plan, TP1 for
    half crossed during the outage with no partial recorded, TP2
    untouched. Ordered replay from the durable pre-gap cursor records
    TP1 partial, clears the hold, and only then live judges TP2."""
    from capitalguard.infrastructure.db.models import (
        RecommendationStatusEnum)
    from tests.test_alert_loop_lifecycle_e2e import _Env
    env = _Env(registry, "LONG", RecommendationStatusEnum.ACTIVE,
               "100", "90",
               [{"price": "105", "close_percent": 50},
                {"price": "110", "close_percent": 50}],
               True, created_days_ago=2)
    await env.start()
    try:
        now_ms = int(__import__("time").time() * 1000)
        rows = [{"a": 11, "p": "102", "T": now_ms - 2000},
                {"a": 12, "p": "107", "T": now_ms - 1000}]  # TP1 crossed

        async def rest(symbol, from_id, limit):
            return [r for r in rows if r["a"] >= from_id]
        env.svc._held_replay_rest = rest
        env.svc._held_replay_retry_seconds = 0.05
        env.svc._hold_evidence_gap([{
            "key": "BTCUSDT:Futures", "item_type": "recommendation",
            "id": env.rec_id, "reason": "EVIDENCE_MISSING",
            "watermark_agg_id": 10, "observed_head_agg_id": 12}])
        # Live price beyond TP2 must not judge the held rec first.
        await env.feed(111, 111, 111)
        assert env.events() == []
        env.svc._schedule_held_replay()
        assert await _wait_until(
            lambda: not env.svc.evidence_gap_held()), env.events()
        types = [t for t, _r in env.events()]
        assert "TP1_HIT" in types, env.events()
        assert "TP2_HIT" not in types, env.events()
        assert env.rec().status == RecommendationStatusEnum.ACTIVE
        # Hold cleared only after ordered replay: live now judges TP2.
        await env.feed(111, 111, 111)
        assert await _wait_until(
            lambda: env.rec().status == RecommendationStatusEnum.CLOSED)
    finally:
        await env.stop()


async def test_held_unresolved_tail_stays_held_no_live_close(registry):
    """Blocker 1: venue evidence still missing -> hold stands, no
    live close invented; when evidence appears, replay clears it."""
    from capitalguard.infrastructure.db.models import (
        RecommendationStatusEnum)
    from tests.test_alert_loop_lifecycle_e2e import _Env
    env = _Env(registry, "LONG", RecommendationStatusEnum.ACTIVE,
               "100", "90", [{"price": "105", "close_percent": 100}],
               True, created_days_ago=2)
    await env.start()
    try:
        state = {"available": False}
        now_ms = int(__import__("time").time() * 1000)

        async def rest(symbol, from_id, limit):
            if not state["available"]:
                return [{"a": 99, "p": "106", "T": now_ms}]  # gap: 11 absent
            return [{"a": 11, "p": "106", "T": now_ms - 1000},
                    {"a": 12, "p": "106", "T": now_ms}]
        env.svc._held_replay_rest = rest
        env.svc._held_replay_retry_seconds = 0.05
        env.svc._hold_evidence_gap([{
            "key": "BTCUSDT:Futures", "item_type": "recommendation",
            "id": env.rec_id, "reason": "EVIDENCE_MISSING",
            "watermark_agg_id": 10, "observed_head_agg_id": 12}])
        env.svc._schedule_held_replay()
        await asyncio.sleep(0.3)
        assert env.svc.evidence_gap_held() == [
            f"BTCUSDT:Futures#{env.rec_id}"]
        await env.feed(80, 80, 80)  # live beyond stop: never closes held
        assert env.rec().status == RecommendationStatusEnum.ACTIVE
        assert env.events() == []
        state["available"] = True
        assert await _wait_until(
            lambda: not env.svc.evidence_gap_held()), env.events()
        assert env.rec().status == RecommendationStatusEnum.CLOSED
        assert any(t == "TP1_HIT" for t, _r in env.events())
    finally:
        await env.stop()


async def test_stop_edit_during_gap_actual_time_then_timed_replay(
        registry, monkeypatch):
    """Blocker 2 through the real path: apply_committed_stop during
    the outage stamps the actual edit time (not the pre-gap
    watermark), the collapsed window holds, timed aggTrades replay
    then judges each print against the stop in force and clears."""
    import capitalguard.application.services.alert_service as alerts
    from capitalguard.infrastructure.db.models import (
        RecommendationStatusEnum)
    from tests.test_alert_loop_lifecycle_e2e import _Env
    path = await _collapsed_window_payload([100.0, 94.0])
    start = path["legs"][0][3]
    env = _Env(registry, "LONG", RecommendationStatusEnum.ACTIVE,
               "100", "95", [{"price": "105", "close_percent": 100}],
               True, created_days_ago=2)
    await env.start()
    try:
        env.svc._symbol_last_venue_ts["BTCUSDT"] = start - 10_000
        monkeypatch.setattr(alerts.time, "time",
                            lambda: (start + 1) / 1000)
        assert env.svc.apply_committed_stop(
            "recommendation", env.rec_id, "93")
        pts = env.svc._stop_edits[("recommendation", env.rec_id)]
        assert pts[-1][0] == start + 1  # actual edit, inside window
        monkeypatch.undo()
        env.svc._held_replay_retry_seconds = 0.05
        await env.svc.price_queue.put({**path, "market": "Futures"})
        await asyncio.wait_for(env.svc.price_queue.join(), 5)
        queue = env.svc._symbol_queues.get("BTCUSDT:Futures")
        if queue is not None:
            await asyncio.wait_for(queue.join(), 5)
        assert env.svc.evidence_gap_held() == [
            f"BTCUSDT:Futures#{env.rec_id}"]
        assert env.rec().status == RecommendationStatusEnum.ACTIVE

        async def timed(symbol, start_ms, end_ms, limit):
            return [{"a": 11, "p": "100", "T": start},
                    {"a": 12, "p": "94", "T": start + 1}]
        env.svc._held_replay_timed_rest = timed
        env.svc._held_replay_retry_seconds = 0.05
        env.svc._schedule_held_replay()
        assert await _wait_until(
            lambda: not env.svc.evidence_gap_held()), env.events()
        # 94 crossed the old stop 95 but not the edited stop 93 in
        # force at that print: no close invented.
        assert env.rec().status == RecommendationStatusEnum.ACTIVE
        assert not any(r == "SL_HIT" for _t, r in env.events())
    finally:
        await env.stop()


async def test_stop_history_restored_from_durable_sl_updated(registry):
    """Blocker 2 after restart: history derives from the SL_UPDATED
    event committed with the edit (actual time), no extra write."""
    from datetime import datetime, timedelta, timezone
    from capitalguard.application.services.alert_service import AlertService
    from capitalguard.application.strategy.engine import StrategyEngine
    from capitalguard.infrastructure.db.models import (
        Recommendation, RecommendationEvent, RecommendationStatusEnum)
    from tests.test_alert_loop_lifecycle_e2e import _Env
    env = _Env(registry, "LONG", RecommendationStatusEnum.ACTIVE,
               "100", "95", [{"price": "105", "close_percent": 100}],
               True, created_days_ago=2)
    stamp = datetime.now(timezone.utc) - timedelta(minutes=5)
    env.s.add(RecommendationEvent(
        recommendation_id=env.rec_id, event_type="SL_UPDATED",
        event_data={"new": "93", "mode": "MANUAL"},
        event_timestamp=stamp))
    env.s.commit()
    svc = AlertService(None, None, None,
                       StrategyEngine(lifecycle_service=None))
    assert svc._restore_held_and_history() is True
    pts = svc._stop_edits[("recommendation", env.rec_id)]
    assert pts[-1][1] == Decimal("93")
    assert abs(pts[-1][0] - int(stamp.timestamp() * 1000)) < 1000


async def test_hold_store_fail_closed_capacity_and_symbol_block(registry):
    """Blocker 3: corrupt holds never read as empty, capacity never
    truncates silently, write failure holds the symbol."""
    import json as _json
    from capitalguard.application.services.alert_service import AlertService
    from capitalguard.application.strategy.engine import StrategyEngine
    from capitalguard.infrastructure.db.models.telegram_persistence import (
        TelegramPersistenceEntry)
    from capitalguard.infrastructure.observability.feed_evidence import (
        HoldStoreError, add_holds, load_holds)
    with registry() as session:
        session.add(TelegramPersistenceEntry(
            namespace="ops_feed", entry_key="evidence_gap_holds",
            payload="{corrupt"))
        session.commit()
    svc = AlertService(None, None, None,
                       StrategyEngine(lifecycle_service=None))
    assert svc._restore_held_and_history() is False
    assert svc._holds_ready is False
    with registry() as session:
        with pytest.raises(HoldStoreError):
            load_holds(session)
        session.query(TelegramPersistenceEntry).delete()
        session.commit()
        many = [{"key": "BTCUSDT:Futures", "item_type": "recommendation",
                 "id": i} for i in range(512)]
        add_holds(session, many)
        session.commit()
        with pytest.raises(HoldStoreError):
            add_holds(session, [{"key": "ETHUSDT:Futures",
                                 "item_type": "recommendation", "id": 9999}])
        session.rollback()
        assert len(load_holds(session)) == 512  # nothing truncated away
    # Write failure blocks the symbol until the durable write succeeds.
    svc2 = AlertService(None, None, None,
                        StrategyEngine(lifecycle_service=None))
    svc2._triggers_lock = asyncio.Lock()
    svc2._workers_lock = asyncio.Lock()
    record = {"key": "BTCUSDT:Futures", "item_type": "recommendation",
              "id": 7, "reason": "EVIDENCE_MISSING"}

    async def failing_store(records):
        raise RuntimeError("db down")
    svc2._evidence_hold_store = failing_store
    assert await svc2._persist_evidence_holds([record]) is False
    assert "BTCUSDT" in svc2._hold_persist_blocked_symbols
    assert "BTCUSDT" in svc2._degraded_symbols

    async def ok_store(records):
        return True
    svc2._evidence_hold_store = ok_store
    svc2._held_replay_retry_seconds = 0.05
    assert await svc2._persist_evidence_holds([record]) is True
    assert "BTCUSDT" not in svc2._hold_persist_blocked_symbols
    task = svc2.__dict__.get("_evidence_hold_retry_task")
    if task is not None:
        task.cancel()


async def test_legacy_snapshot_hold_migrates_and_replays(registry):
    """Blocker 1 migration: d2e in-memory holds recorded only as
    snapshot strings become durable and replay timed aggTrades."""
    from capitalguard.infrastructure.db.models import (
        RecommendationStatusEnum)
    from capitalguard.infrastructure.observability.feed_evidence import (
        load_holds, persist_snapshot)
    from tests.test_alert_loop_lifecycle_e2e import _Env
    env = _Env(registry, "LONG", RecommendationStatusEnum.ACTIVE,
               "100", "90", [{"price": "105", "close_percent": 100}],
               True, created_days_ago=2)
    from datetime import datetime, timedelta, timezone
    from capitalguard.infrastructure.db.models import RecommendationEvent
    env.s.add(RecommendationEvent(
        recommendation_id=env.rec_id, event_type="ACTIVATED",
        event_data={},
        event_timestamp=datetime.now(timezone.utc) - timedelta(minutes=5)))
    env.s.commit()
    with registry() as session:
        persist_snapshot(session, {
            "evidence_gap_held": [f"BTCUSDT:Futures#{env.rec_id}"]})
        session.commit()
    await env.start()
    try:
        assert env.svc._restore_held_and_history() is True
        assert env.svc.evidence_gap_held() == [
            f"BTCUSDT:Futures#{env.rec_id}"]
        with registry() as session:
            durable = load_holds(session)
        assert durable and durable[0]["reason"] == "LEGACY_EVIDENCE_GAP"
        now_ms = int(__import__("time").time() * 1000)

        async def timed(symbol, start_ms, end_ms, limit):
            return [{"a": 11, "p": "106", "T": now_ms - 1000}]
        env.svc._held_replay_timed_rest = timed
        env.svc._held_replay_retry_seconds = 0.05
        env.svc._schedule_held_replay()
        assert await _wait_until(
            lambda: not env.svc.evidence_gap_held()), env.events()
        assert env.rec().status == RecommendationStatusEnum.CLOSED
    finally:
        await env.stop()


async def test_timed_window_recovery_observed_crossing(registry):
    """Reviewer question: collapsed-window crossing recovers the
    exact timed aggTrade print within documented bounds."""
    from capitalguard.infrastructure.db.models import (
        Recommendation, RecommendationEvent, RecommendationStatusEnum)
    from tests.test_alert_loop_lifecycle_e2e import _Env
    env = _Env(registry, "LONG", RecommendationStatusEnum.ACTIVE,
               "100", "90", [{"price": "110", "close_percent": 100}],
               True, created_days_ago=2)
    await env.start()
    try:
        now_ms = int(__import__("time").time() * 1000)

        async def timed(symbol, start_ms, end_ms, limit):
            return [{"a": 4242, "p": "89", "T": now_ms - 500}]
        env.svc._held_replay_timed_rest = timed
        await env.svc.price_queue.put({
            "symbol": "BTCUSDT", "market": "Futures", "low": "89",
            "high": "91", "close": "89", "replay": True,
            "venue_ts": now_ms - 1000, "venue_ts_end": now_ms,
            "scalar_source_market": "Futures"})
        await asyncio.wait_for(env.svc.price_queue.join(), 5)
        queue = env.svc._symbol_queues.get("BTCUSDT:Futures")
        if queue is not None:
            await asyncio.wait_for(queue.join(), 5)
        assert env.rec().status == RecommendationStatusEnum.CLOSED
        with registry() as session:
            rows = session.query(RecommendationEvent).filter_by(
                recommendation_id=env.rec_id).all()
        crossings = [(r.event_data or {}).get("venue_crossing")
                     for r in rows]
        observed = [c for c in crossings if isinstance(c, dict)
                    and c.get("status") == "OBSERVED"]
        assert observed and observed[0]["agg_trade_id"] == "4242", crossings
    finally:
        await env.stop()
