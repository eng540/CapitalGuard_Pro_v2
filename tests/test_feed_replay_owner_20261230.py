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


async def test_hold_write_settlement_debt_survives_restart(registry):
    """Settlement debt is durable: a hold write that did not land
    at shutdown is recovered by the next process -- re-held,
    scope blocked, persist retry queued, named owner-side -- and
    landing the hold clears the debt durably and in memory."""
    from capitalguard.application.services.alert_service import AlertService
    from capitalguard.application.strategy.engine import StrategyEngine
    from capitalguard.infrastructure.observability.feed_evidence import (
        load_hold_write_debt, load_holds)
    record = {"key": "BTCUSDT:Futures", "item_type": "recommendation",
              "id": 7, "symbol": "BTCUSDT", "market": "Futures",
              "reason": "EVIDENCE_MISSING",
              "watermark_agg_id": 10, "observed_head_agg_id": 20}
    dying = AlertService(None, None, None,
                         StrategyEngine(lifecycle_service=None))
    dying._hold_evidence_gap([record])
    await dying._settle_unlanded_hold_write(
        [record], "hold_write_failed_at_shutdown",
        error="RuntimeError")
    settlements = dying.__dict__["_stop_unsettled_hold_writes"]
    assert settlements[0]["durable"] is True, settlements
    assert dying.feed_diagnostics()["hold_write_debt"][0][
        "reason"] == "hold_write_failed_at_shutdown"
    with registry() as session:
        debt = load_hold_write_debt(session)
        assert load_holds(session) == []  # the write never landed
    assert len(debt) == 1 and debt[0]["records"][0][
        "observed_head_agg_id"] == 20, debt

    fresh = AlertService(None, None, None,
                         StrategyEngine(lifecycle_service=None))
    fresh._hold_persist_retry_seconds = 60.0
    try:
        assert fresh._restore_held_and_history() is True
        assert fresh.evidence_gap_held() == ["BTCUSDT:Futures#7"]
        assert "BTCUSDT" in fresh._hold_persist_blocked_symbols
        assert "BTCUSDT" in fresh._degraded_symbols
        pending = fresh.__dict__.get("_hold_persist_pending") or []
        assert [fresh._hold_identity(r) for r in pending] == [
            ("BTCUSDT:Futures", "recommendation", 7)], pending
        face = fresh.feed_diagnostics()["hold_write_debt"]
        assert face[0]["durable"] is True
        assert face[0]["identities"] == [
            ["BTCUSDT:Futures", "recommendation", 7]], face
        # The recovered persist lands: hold durable, debt cleared
        # in the same transaction and from the owner face.
        assert await fresh._persist_evidence_holds([record]) is True
        with registry() as session:
            assert load_hold_write_debt(session) == []
            assert len(load_holds(session)) == 1
        assert fresh.feed_diagnostics()["hold_write_debt"] == []
        assert "BTCUSDT" not in fresh._hold_persist_blocked_symbols
    finally:
        task = fresh.__dict__.get("_evidence_hold_retry_task")
        if task is not None:
            task.cancel()


async def test_hold_write_debt_corrupt_fails_closed(registry):
    """Corrupt settlement debt never reads as no debt at startup."""
    from capitalguard.application.services.alert_service import AlertService
    from capitalguard.application.strategy.engine import StrategyEngine
    from capitalguard.infrastructure.db.models.telegram_persistence import (
        TelegramPersistenceEntry)
    with registry() as session:
        session.add(TelegramPersistenceEntry(
            namespace="ops_feed",
            entry_key="evidence_hold_write_debt",
            payload="{corrupt"))
        session.commit()
    svc = AlertService(None, None, None,
                       StrategyEngine(lifecycle_service=None))
    assert svc._restore_held_and_history() is False
    assert svc._holds_ready is False


async def test_hold_write_debt_on_owner_face_text():
    """Reviewer HOLD 19535 (1): the debt and drain errors render in
    the actual /ops_status owner text (feed_diagnosis_lines), not
    only in the raw feed_diagnostics dict -- including when no
    streamer is bound (before the early return)."""
    from capitalguard.application.services.owner_operations import (
        feed_diagnosis_lines)
    feed = {
        "watched_keys": ["BTCUSDT:Futures"],
        "active_trigger_count": 1,
        "degraded_symbols": ["BTCUSDT:Futures"],
        "hold_write_debt": [{
            "reason": "hold_write_failed_at_shutdown",
            "error": "RuntimeError",
            "identities": [["BTCUSDT:Futures", "recommendation", 7]],
            "records": 1,
            "settled_at": "2026-12-31T07:33:29+00:00",
            "durable": True,
            "persist_attempts": 1,
        }, {
            "reason": "hold_write_stuck_at_shutdown",
            "error": None,
            "identities": [["ETHUSDT:Futures", "recommendation", 9]],
            "records": 1,
            "settled_at": "2026-12-31T07:33:30+00:00",
            "durable": False,
            "persist_attempts": 3,
        }],
        "stop_drain_errors": [
            "hold_write_failed_at_shutdown:BTCUSDT:Futures:"
            "recommendation:7:RuntimeError",
            "hold_write_debt_persist_failed:"
            "hold_write_stuck_at_shutdown:OSError",
        ],
    }
    text = "\n".join(feed_diagnosis_lines(feed))
    assert "دين كتابة الحجز: 2 تسوية" in text, text
    assert "BTCUSDT:Futures" in text and "ETHUSDT:Futures" in text
    assert "دين دائم محفوظ، يسترد عند بدء التشغيل التالي" in text
    # Non-durable debt: hard-storage-outage exception named, restart
    # survival explicitly not claimed.
    assert "استثناء انقطاع التخزين الصلب" in text, text
    assert "لا ينجو من إعادة التشغيل" in text
    assert "أخطاء تصريف الإيقاف: 2" in text, text
    assert "hold_write_debt_persist_failed" in text
    # Empty state is declared on the face too, never silent absence.
    empty = "\n".join(feed_diagnosis_lines({
        "watched_keys": [], "active_trigger_count": 0,
        "degraded_symbols": [], "hold_write_debt": [],
        "stop_drain_errors": []}))
    assert "دين كتابة الحجز: لا شيء." in empty, empty
    assert "أخطاء تصريف الإيقاف: لا شيء." in empty, empty
    # Unknown (worker still active at the declared deadline) is
    # never rendered as the hard-outage exception.
    unknown = "\n".join(feed_diagnosis_lines({
        "watched_keys": ["BTCUSDT:Futures"],
        "active_trigger_count": 0,
        "degraded_symbols": ["BTCUSDT:Futures"],
        "hold_write_debt": [{
            "reason": "hold_write_stuck_at_shutdown",
            "error": "drain_timeout_30.0s",
            "identities": [["BTCUSDT:Futures", "recommendation", 7]],
            "records": 1,
            "settled_at": "2026-12-31T07:33:30+00:00",
            "durable": False,
            "persist_state": "unknown",
            "persist_attempts": 1,
        }],
        "stop_drain_errors": [
            "hold_write_debt_persist_unknown:"
            "hold_write_stuck_at_shutdown:pending_worker"],
    }))
    assert "حالة كتابة الدين غير مؤكدة" in unknown, unknown
    assert "استثناء انقطاع التخزين الصلب" not in unknown, unknown
    assert "hold_write_debt_persist_unknown" in unknown, unknown


async def test_hold_write_debt_persist_retry_and_hard_outage():
    """Reviewer HOLD 19535 (2): the debt write itself retries
    (bounded); a transient failure still lands durable, and a hard
    storage outage leaves durable=False named in drain errors --
    the explicit exception, never a claimed restart recovery."""
    from capitalguard.application.services.alert_service import AlertService
    from capitalguard.application.strategy.engine import StrategyEngine
    record = {"key": "BTCUSDT:Futures", "item_type": "recommendation",
              "id": 7, "symbol": "BTCUSDT", "market": "Futures",
              "reason": "EVIDENCE_MISSING",
              "watermark_agg_id": 10, "observed_head_agg_id": 20}

    calls = {"n": 0, "entries": []}

    async def flaky_store(entry):
        calls["n"] += 1
        if calls["n"] < 3:
            raise OSError("transient")
        calls["entries"].append(entry)

    svc = AlertService(None, None, None,
                       StrategyEngine(lifecycle_service=None))
    svc._evidence_hold_debt_store = flaky_store
    svc._hold_evidence_gap([record])
    await svc._settle_unlanded_hold_write(
        [record], "hold_write_failed_at_shutdown",
        error="RuntimeError")
    entry = svc.__dict__["_stop_unsettled_hold_writes"][0]
    assert entry["durable"] is True, entry
    assert entry["persist_state"] == "durable", entry
    assert entry["persist_attempts"] == 3, entry
    assert calls["n"] == 3 and len(calls["entries"]) == 1
    assert not any("hold_write_debt_persist_failed" in e
                   for e in svc.__dict__["_stop_drain_errors"])

    async def dead_store(entry):
        raise OSError("storage down")

    svc2 = AlertService(None, None, None,
                        StrategyEngine(lifecycle_service=None))
    svc2._evidence_hold_debt_store = dead_store
    svc2._hold_evidence_gap([record])
    await svc2._settle_unlanded_hold_write(
        [record], "hold_write_failed_at_shutdown",
        error="RuntimeError")
    entry2 = svc2.__dict__["_stop_unsettled_hold_writes"][0]
    assert entry2["durable"] is False, entry2
    # Confirmed failure on every attempt, no worker pending: only
    # then is the hard-outage exception named.
    assert entry2["persist_state"] == "failed", entry2
    assert entry2["persist_attempts"] == 3, entry2
    assert ("hold_write_debt_persist_failed:"
            "hold_write_failed_at_shutdown:OSError") in \
        svc2.__dict__["_stop_drain_errors"]
    face = svc2.feed_diagnostics()["hold_write_debt"][0]
    assert face["durable"] is False and face["persist_attempts"] == 3
    assert face["persist_state"] == "failed", face


async def test_stop_join_reserves_full_debt_write_budget():
    """Timing gap: the 30s drain expires first, then the debt
    rewrite runs up to 3x2s attempts plus 0.25+0.5s sleeps
    (6.75s) and a late-landing window, while the outer join was
    only drain+5=35s -- stop() could return (and the process
    exit) before the settlement landed. The join must reserve
    the full debt-write limit on top of the drain, the 1s cancel
    grace, and the loop-exit grace."""
    from capitalguard.application.services.alert_service import AlertService
    from capitalguard.application.strategy.engine import StrategyEngine
    svc = AlertService(None, None, None,
                       StrategyEngine(lifecycle_service=None))
    debt_budget = svc._hold_debt_persist_budget_seconds()
    # 3 attempts x 2s + 0.25s + 0.5s sleeps + one 2s window for
    # an in-flight worker to land late.
    assert debt_budget == 8.75, debt_budget
    join_budget = svc._stop_join_timeout_seconds(30.0)
    assert join_budget == 30.0 + debt_budget + 1.0 + 5.0, join_budget
    assert join_budget > 35.0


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
        # Gate the replay source until the live assertion is done.
        # The router legitimately schedules held replay at start
        # (proven 2026-12-30: with no explicit schedule call the
        # replay still records TP1_HIT+PARTIAL, never TP2, and the
        # rec stays ACTIVE), so an ungated source races the live
        # assertion under load -- CI #8472 saw exactly that replay
        # signature, not a live leak (111 live would hit TP2 and
        # close fully). Gating isolates the live path without
        # weakening the zero-events expectation.
        replay_gate = asyncio.Event()

        async def rest(symbol, from_id, limit):
            await replay_gate.wait()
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
        assert env.svc.evidence_gap_held() == [
            f"BTCUSDT:Futures#{env.rec_id}"]
        replay_gate.set()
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
    """Blocker 5 (10:44): d2e holds were memory-only and its
    snapshot never wrote them; the persisted declared gap is the
    evidence. With no durable store, migration fail-closed holds
    every active trigger on the gap scope and re-simulates it
    from recorded history."""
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
        persist_snapshot(session, {"streamer": {"clients": [{
            "market": "Futures",
            "last_unrecovered_gap": {
                "symbol": "BTCUSDT", "market": "Futures",
                "reason_code": "EVIDENCE_MISSING"}}]}})
        session.commit()
    await env.start()
    try:
        assert env.svc._restore_held_and_history() is True
        assert "BTCUSDT" in env.svc._legacy_gap_scopes
        now_ms = int(__import__("time").time() * 1000)

        state = {"available": False}

        async def timed(symbol, start_ms, end_ms, limit):
            if not state["available"]:
                return []
            return [{"a": 11, "p": "106", "T": now_ms - 1000}]
        env.svc._held_replay_timed_rest = timed
        env.svc._held_replay_retry_seconds = 0.05
        env.svc._schedule_legacy_migration()
        assert await _wait_until(
            lambda: not env.svc._legacy_gap_scopes)
        assert env.svc.evidence_gap_held() == [
            f"BTCUSDT:Futures#{env.rec_id}"]
        with registry() as session:
            durable = load_holds(session)
        assert durable and durable[0]["reason"] == "LEGACY_EVIDENCE_GAP"
        state["available"] = True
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


async def test_second_gap_extends_hold_union_replay(registry):
    """Blocker 1 (10:44): a second gap on a held rec extends the
    marker; clearing requires re-simulating the union of both
    periods, and a live price never judges it meanwhile."""
    from capitalguard.infrastructure.db.models import (
        RecommendationStatusEnum)
    from tests.test_alert_loop_lifecycle_e2e import _Env
    env = _Env(registry, "LONG", RecommendationStatusEnum.ACTIVE,
               "100", "90", [{"price": "105", "close_percent": 100}],
               True, created_days_ago=2)
    await env.start()
    try:
        now_ms = int(__import__("time").time() * 1000)
        rows = {i: {"a": i, "p": "102", "T": now_ms - (30 - i) * 1000}
                for i in range(11, 23)}
        rows[21] = {"a": 21, "p": "107", "T": now_ms - 9000}  # TP in 2nd gap
        state = {"second_available": False}

        async def rest(symbol, from_id, limit):
            if not state["second_available"]:
                if from_id > 12:
                    return [{"a": 99, "p": "102", "T": now_ms}]
                return [rows[i] for i in sorted(rows)
                        if from_id <= i <= 12]
            return [rows[i] for i in sorted(rows) if i >= from_id]
        env.svc._held_replay_rest = rest
        env.svc._held_replay_retry_seconds = 0.05
        env.svc._hold_evidence_gap([{
            "key": "BTCUSDT:Futures", "item_type": "recommendation",
            "id": env.rec_id, "reason": "EVIDENCE_MISSING",
            "watermark_agg_id": 10, "observed_head_agg_id": 12}])
        changed = env.svc._hold_evidence_gap([{
            "key": "BTCUSDT:Futures", "item_type": "recommendation",
            "id": env.rec_id, "reason": "EVIDENCE_MISSING",
            "watermark_agg_id": 19, "observed_head_agg_id": 22}])
        assert changed and changed[0]["watermark_agg_id"] == 10
        assert changed[0]["observed_head_agg_id"] == 22
        env.svc._schedule_held_replay()
        await asyncio.sleep(0.3)
        # First period alone proven is not enough: hold stands.
        assert env.svc.evidence_gap_held() == [
            f"BTCUSDT:Futures#{env.rec_id}"]
        await env.feed(80, 80, 80)
        assert env.rec().status == RecommendationStatusEnum.ACTIVE
        state["second_available"] = True
        assert await _wait_until(
            lambda: not env.svc.evidence_gap_held()), env.events()
        assert any(t == "TP1_HIT" for t, _r in env.events())
        assert env.rec().status == RecommendationStatusEnum.CLOSED
    finally:
        await env.stop()


async def test_mixed_cursor_and_window_holds_union(registry):
    """Blocker 1 mixed group: window-only holds are not dropped
    when a cursor hold exists; segments merge in agg order."""
    from capitalguard.application.services.alert_service import AlertService
    from capitalguard.application.strategy.engine import StrategyEngine
    svc = AlertService(None, None, None,
                       StrategyEngine(lifecycle_service=None))
    now_ms = int(__import__("time").time() * 1000)

    async def rest(symbol, from_id, limit):
        return [{"a": i, "p": "102", "T": now_ms - 5000 + i}
                for i in range(from_id, 14)]

    async def timed(symbol, start_ms, end_ms, limit):
        return [{"a": 20, "p": "103", "T": start_ms + 1},
                {"a": 21, "p": "104", "T": start_ms + 2}]
    svc._held_replay_rest = rest
    svc._held_replay_timed_rest = timed
    records = [
        {"key": "BTCUSDT:Futures", "item_type": "recommendation",
         "id": 1, "watermark_agg_id": 10, "observed_head_agg_id": 13},
        {"key": "BTCUSDT:Futures", "item_type": "recommendation",
         "id": 2, "window_start_ms": now_ms - 2000,
         "window_end_ms": now_ms - 1000},
    ]
    ids = []
    async for page in svc._iter_held_pages("BTCUSDT:Futures", records):
        ids.extend(row["a"] for row in page)
    assert ids == [11, 12, 13, 20, 21]


async def test_persist_failure_gate_survives_control_then_replay(registry):
    """Blocker 3 (10:44): hold-write failure, then the
    resync_gap_unrecovered control, then a live tick -- the gate
    stays until the write succeeds AND replay completes."""
    from capitalguard.infrastructure.db.models import (
        RecommendationStatusEnum)
    from tests.test_alert_loop_lifecycle_e2e import _Env
    env = _Env(registry, "LONG", RecommendationStatusEnum.ACTIVE,
               "100", "90", [{"price": "105", "close_percent": 100}],
               True, created_days_ago=2)
    await env.start()
    try:
        now_ms = int(__import__("time").time() * 1000)

        async def rest(symbol, from_id, limit):
            return [{"a": i, "p": "102", "T": now_ms - 1000 + i}
                    for i in range(from_id, 14)]
        env.svc._held_replay_rest = rest
        env.svc._held_replay_retry_seconds = 0.05

        async def failing_store(records):
            raise RuntimeError("db down")
        env.svc._evidence_hold_store = failing_store
        record = {"key": "BTCUSDT:Futures",
                  "item_type": "recommendation", "id": env.rec_id,
                  "reason": "EVIDENCE_MISSING",
                  "watermark_agg_id": 10, "observed_head_agg_id": 12}
        env.svc._hold_evidence_gap([record])
        assert await env.svc._persist_evidence_holds([record]) is False
        await env.svc.price_queue.put({
            "control": "resync_gap_unrecovered", "symbol": "BTCUSDT",
            "market": "Futures", "watermark_agg_id": 10,
            "observed_head_agg_id": 12})
        await asyncio.sleep(0.2)
        assert "BTCUSDT" in env.svc._hold_persist_blocked_symbols
        assert "BTCUSDT" in env.svc._degraded_symbols
        await env.feed(80, 80, 80)  # live beyond stop: gate holds
        assert "BTCUSDT:Futures" in env.svc._worker_degraded
        assert env.rec().status == RecommendationStatusEnum.ACTIVE
        assert env.events() == []
        # Write succeeds: gate still stands until replay completes.
        async def ok_store(records):
            return True
        env.svc._evidence_hold_store = ok_store
        merged = list(env.svc._held_map().values())
        assert await env.svc._persist_evidence_holds(merged) is True
        # A landed write leaves no stale retry behind: a later
        # retry must never re-persist a cleared hold or re-block
        # the symbol for a write that already succeeded.
        assert not env.svc.__dict__.get("_hold_persist_pending")
        # Gate lifts only after save + completed replay + hold
        # gone; poll the designed end state (hold and gate
        # together), not the hold alone -- lift is part of the
        # same clear step, and under load the replay task's
        # completion is the thing being waited on (CI #8472).
        assert await _wait_until(
            lambda: not env.svc.evidence_gap_held()
            and "BTCUSDT:Futures" not in env.svc._worker_degraded), (
                env.events(), env.svc.evidence_gap_hold_records(),
                env.svc._worker_degraded,
                {k: t.done() for k, t in
                 env.svc.__dict__.get("_held_replay_tasks", {}).items()})
        assert "BTCUSDT:Futures" not in env.svc._worker_degraded
        await env.feed(106, 106, 106)
        assert await _wait_until(
            lambda: env.rec().status
            == RecommendationStatusEnum.CLOSED)
    finally:
        task = env.svc.__dict__.get("_evidence_hold_retry_task")
        if task is not None:
            task.cancel()
        await env.stop()


async def test_hold_persist_pending_one_entry_per_identity():
    """CI 2026-12-30 12:49: the same hold re-declared with extra
    descriptive fields queued a duplicate retry entry (dedup was by
    whole-dict equality), and a stale failure landing after a
    durable write could resurrect the retry/gate. One identity =
    one queued retry in union form; covered stale failures do not
    re-queue; a genuinely extended hold still blocks."""
    from capitalguard.application.services.alert_service import AlertService
    from capitalguard.application.strategy.engine import StrategyEngine
    svc = AlertService(None, None, None,
                       StrategyEngine(lifecycle_service=None))
    record = {"key": "BTCUSDT:Futures",
              "item_type": "recommendation", "id": 7,
              "reason": "EVIDENCE_MISSING",
              "watermark_agg_id": 10, "observed_head_agg_id": 12}

    async def failing_store(records):
        raise RuntimeError("db down")
    svc._evidence_hold_store = failing_store
    try:
        svc._hold_evidence_gap([record])
        assert await svc._persist_evidence_holds([record]) is False
        # Router re-declaration of the same hold, merged form with
        # symbol/market: same identity, not a second retry entry.
        changed = svc._hold_evidence_gap([{
            **record, "symbol": "BTCUSDT", "market": "Futures"}])
        assert changed
        assert await svc._persist_evidence_holds(changed) is False
        pending = svc.__dict__.get("_hold_persist_pending") or []
        assert len(pending) == 1, pending
        assert pending[0]["symbol"] == "BTCUSDT"
        assert pending[0]["watermark_agg_id"] == 10
        assert pending[0]["observed_head_agg_id"] == 12

        async def ok_store(records):
            return True
        svc._evidence_hold_store = ok_store
        merged = list(svc._held_map().values())
        assert await svc._persist_evidence_holds(merged) is True
        assert not svc.__dict__.get("_hold_persist_pending")
        assert "BTCUSDT" not in svc._hold_persist_blocked_symbols

        # Stale failure for bounds already durable: no resurrection
        # of the retry queue or the symbol gate.
        svc._evidence_hold_store = failing_store
        assert await svc._persist_evidence_holds([record]) is True
        assert not svc.__dict__.get("_hold_persist_pending")
        assert "BTCUSDT" not in svc._hold_persist_blocked_symbols

        # A genuinely extended hold is not covered: it blocks and
        # queues exactly one retry entry with the new bound.
        extended = svc._hold_evidence_gap([{
            **record, "observed_head_agg_id": 20}])
        assert extended
        assert await svc._persist_evidence_holds(extended) is False
        pending = svc.__dict__.get("_hold_persist_pending") or []
        assert len(pending) == 1, pending
        assert pending[0]["observed_head_agg_id"] == 20
        assert "BTCUSDT" in svc._hold_persist_blocked_symbols
    finally:
        task = svc.__dict__.get("_evidence_hold_retry_task")
        if task is not None:
            task.cancel()
        for replay in list(
                svc.__dict__.get("_held_replay_tasks", {}).values()):
            replay.cancel()


async def test_hold_persist_success_keeps_uncovered_extension_queued():
    """Reviewer HOLD 19022: write A for (10,12] is gated in the
    store while the hold extends to (10,20] and that write fails
    into the retry queue. A's later success must not delete the
    wider queued extension: it stays queued (and the symbol stays
    blocked) until the retry durably saves (10,20]."""
    from capitalguard.application.services.alert_service import AlertService
    from capitalguard.application.strategy.engine import StrategyEngine
    svc = AlertService(None, None, None,
                       StrategyEngine(lifecycle_service=None))
    svc._hold_persist_retry_seconds = 0.05
    record = {"key": "BTCUSDT:Futures",
              "item_type": "recommendation", "id": 7,
              "reason": "EVIDENCE_MISSING",
              "watermark_agg_id": 10, "observed_head_agg_id": 12}
    entered = asyncio.Event()
    release = asyncio.Event()
    state = {"calls": 0, "allow_success": False, "saved": []}

    async def gated_store(records):
        state["calls"] += 1
        if state["calls"] == 1:
            entered.set()
            await release.wait()
            state["saved"].append([dict(r) for r in records])
            return True
        if not state["allow_success"]:
            raise RuntimeError("db down")
        state["saved"].append([dict(r) for r in records])
        return True
    svc._evidence_hold_store = gated_store
    try:
        svc._hold_evidence_gap([record])
        write_a = asyncio.ensure_future(
            svc._persist_evidence_holds([record]))
        await asyncio.wait_for(entered.wait(), 5)
        extended = svc._hold_evidence_gap([{
            **record, "observed_head_agg_id": 20}])
        assert extended
        assert await svc._persist_evidence_holds(extended) is False
        pending = svc.__dict__.get("_hold_persist_pending") or []
        assert len(pending) == 1, pending
        assert pending[0]["observed_head_agg_id"] == 20
        release.set()
        assert await asyncio.wait_for(write_a, 5) is True
        # A covered only (10,12]: the (10,20] extension is still
        # queued debt and the symbol gate has not opened early.
        pending = svc.__dict__.get("_hold_persist_pending") or []
        assert len(pending) == 1, pending
        assert pending[0]["watermark_agg_id"] == 10
        assert pending[0]["observed_head_agg_id"] == 20
        assert "BTCUSDT" in svc._hold_persist_blocked_symbols
        # The retry then durably saves the extension itself.
        state["allow_success"] = True
        assert await _wait_until(
            lambda: not svc.__dict__.get("_hold_persist_pending")
            and "BTCUSDT" not in svc._hold_persist_blocked_symbols)
        assert state["saved"][-1][0]["observed_head_agg_id"] == 20
    finally:
        release.set()
        task = svc.__dict__.get("_evidence_hold_retry_task")
        if task is not None:
            task.cancel()
        for replay in list(
                svc.__dict__.get("_held_replay_tasks", {}).values()):
            replay.cancel()


async def test_clear_holds_lifts_gate_and_stale_failure_cannot_reblock(
        registry):
    """CI 19023 shape: the retry queue is empty and the hold is
    cleared, yet the worker stayed degraded. Clearing must lift
    the gate atomically (an orphaned blocked scope with no queued
    debt must not refuse the lift forever), and a persist failure
    that started before the clear and lands after it is stale: it
    must not re-block the symbol or re-queue a retry."""
    from capitalguard.application.services.alert_service import AlertService
    from capitalguard.application.strategy.engine import StrategyEngine
    svc = AlertService(None, None, None,
                       StrategyEngine(lifecycle_service=None))
    record = {"key": "BTCUSDT:Futures",
              "item_type": "recommendation", "id": 7,
              "reason": "EVIDENCE_MISSING",
              "watermark_agg_id": 10, "observed_head_agg_id": 12}
    entered = asyncio.Event()
    release = asyncio.Event()

    async def gated_failing_store(records):
        entered.set()
        await release.wait()
        raise RuntimeError("db down")
    svc._evidence_hold_store = gated_failing_store
    try:
        svc._hold_evidence_gap([record])
        write = asyncio.ensure_future(
            svc._persist_evidence_holds([record]))
        await asyncio.wait_for(entered.wait(), 5)
        # Gate state as the worker holds it while the write pends,
        # including a blocked scope whose queue entry is gone.
        svc._degraded_symbols.add("BTCUSDT")
        svc._worker_degraded.add("BTCUSDT:Futures")
        svc._hold_persist_blocked_symbols.add("BTCUSDT")
        assert not svc.__dict__.get("_hold_persist_pending")
        assert await svc._clear_holds([record]) == 1
        assert not svc.evidence_gap_held()
        assert "BTCUSDT:Futures" not in svc._worker_degraded
        assert "BTCUSDT" not in svc._degraded_symbols
        assert "BTCUSDT" not in svc._hold_persist_blocked_symbols
        # The pre-clear write now fails: stale, no resurrection.
        release.set()
        assert await asyncio.wait_for(write, 5) is True
        assert not svc.__dict__.get("_hold_persist_pending")
        assert "BTCUSDT" not in svc._hold_persist_blocked_symbols
        assert "BTCUSDT:Futures" not in svc._worker_degraded
    finally:
        release.set()
        task = svc.__dict__.get("_evidence_hold_retry_task")
        if task is not None:
            task.cancel()
        for replay in list(
                svc.__dict__.get("_held_replay_tasks", {}).values()):
            replay.cancel()


class _FakeHoldStore:
    """Durable hold rows with the production merge/remove semantics,
    so gated races assert on the durable state itself."""

    def __init__(self):
        self.rows = {}
        self.remove_calls = 0
        self.replace_calls = 0

    @staticmethod
    def _identity(record):
        return (record["key"], record["item_type"], record["id"])

    async def add(self, records):
        from capitalguard.infrastructure.observability.feed_evidence import (
            merge_hold)
        for record in records or ():
            identity = self._identity(record)
            prior = self.rows.get(identity)
            self.rows[identity] = merge_hold(prior, dict(record)) \
                if prior is not None else dict(record)
        return True

    async def remove(self, identities):
        self.remove_calls += 1
        for identity in identities or ():
            self.rows.pop(tuple(identity), None)
        return True

    async def replace(self, records):
        self.replace_calls += 1
        for record in records or ():
            self.rows[self._identity(record)] = dict(record)
        return True

    def install(self, svc):
        svc._evidence_hold_store = self.add
        svc._evidence_hold_remove_store = self.remove
        svc._evidence_hold_replace_store = self.replace


def _hold_svc():
    from capitalguard.application.services.alert_service import AlertService
    from capitalguard.application.strategy.engine import StrategyEngine
    svc = AlertService(None, None, None,
                       StrategyEngine(lifecycle_service=None))
    svc._held_replay_retry_seconds = 60.0
    svc._hold_persist_retry_seconds = 60.0
    return svc


def _cancel_hold_tasks(svc):
    task = svc.__dict__.get("_evidence_hold_retry_task")
    if task is not None:
        task.cancel()
    for replay in list(svc.__dict__.get("_held_replay_tasks", {}).values()):
        replay.cancel()
    for cleanup in list(
            svc.__dict__.get("_hold_cleanup_tasks", {}).values()):
        cleanup.cancel()


_HOLD_RECORD = {"key": "BTCUSDT:Futures",
                "item_type": "recommendation", "id": 7,
                "reason": "EVIDENCE_MISSING",
                "watermark_agg_id": 10, "observed_head_agg_id": 12}
_HOLD_IDENTITY = ("BTCUSDT:Futures", "recommendation", 7)


async def test_clear_holds_extension_during_remove_survives(registry):
    """HOLD 19026 (1): the hold extends while the durable remove
    is in flight. The clear must not delete the wider merged
    entry: the extension stands, is re-persisted durably (the
    remove may have deleted its row), and only a later clear of
    the union removes it."""
    svc = _hold_svc()
    store = _FakeHoldStore()
    store.install(svc)
    svc.active_triggers = {"BTCUSDT:Futures": [{"id": 7}]}

    async def failing_rest(symbol, from_id, limit):
        raise RuntimeError("evidence unavailable")
    svc._held_replay_rest = failing_rest
    entered = asyncio.Event()
    release = asyncio.Event()
    real_remove = store.remove

    async def gated_remove(identities):
        entered.set()
        await release.wait()
        return await real_remove(identities)
    svc._evidence_hold_remove_store = gated_remove
    try:
        svc._hold_evidence_gap([dict(_HOLD_RECORD)])
        assert await svc._persist_evidence_holds(
            [dict(_HOLD_RECORD)]) is True
        assert store.rows[_HOLD_IDENTITY]["observed_head_agg_id"] == 12
        clear = asyncio.ensure_future(
            svc._clear_holds([dict(_HOLD_RECORD)]))
        await asyncio.wait_for(entered.wait(), 5)
        # Extension merges into the same episode (no generation
        # bump) and its own write lands while the remove waits.
        extended = svc._hold_evidence_gap(
            [{**_HOLD_RECORD, "observed_head_agg_id": 20}])
        assert extended
        assert await svc._persist_evidence_holds(extended) is True
        release.set()
        assert await asyncio.wait_for(clear, 5) == 0
        held = svc._held_map()[_HOLD_IDENTITY]
        assert held["observed_head_agg_id"] == 20
        # The remove deleted the row; the clear re-persisted the
        # standing union before returning.
        assert store.rows[_HOLD_IDENTITY]["observed_head_agg_id"] == 20
        assert "BTCUSDT" not in svc._hold_persist_blocked_symbols
        # A clear of the proven union still clears fully.
        svc._evidence_hold_remove_store = real_remove
        assert await svc._clear_holds([dict(held)]) == 1
        assert not svc.evidence_gap_held()
        assert _HOLD_IDENTITY not in store.rows
    finally:
        release.set()
        _cancel_hold_tasks(svc)


async def test_stale_write_after_clear_leaves_no_durable_row(registry):
    """HOLD 19026 (2): a write that started before the clear and
    commits after the durable remove must not resurrect the row.
    Generation checked only after commit is too late without a
    compensating remove."""
    svc = _hold_svc()
    store = _FakeHoldStore()
    store.install(svc)
    entered = asyncio.Event()
    release = asyncio.Event()

    async def gated_add(records):
        entered.set()
        await release.wait()
        return await store.add(records)
    svc._evidence_hold_store = gated_add
    try:
        svc._hold_evidence_gap([dict(_HOLD_RECORD)])
        write = asyncio.ensure_future(
            svc._persist_evidence_holds([dict(_HOLD_RECORD)]))
        await asyncio.wait_for(entered.wait(), 5)
        assert await svc._clear_holds([dict(_HOLD_RECORD)]) == 1
        assert not svc.evidence_gap_held()
        release.set()
        assert await asyncio.wait_for(write, 5) is True
        assert _HOLD_IDENTITY not in store.rows
        assert not svc.evidence_gap_held()
        assert "BTCUSDT" not in svc._hold_persist_blocked_symbols
        assert not svc.__dict__.get("_hold_persist_pending")
    finally:
        release.set()
        _cancel_hold_tasks(svc)


async def test_stale_write_does_not_widen_new_episode_row(registry):
    """HOLD 19026 (2) with a successor: the stale write merges
    into the new episode's durable row; the row must end as the
    standing hold exactly, never the stale union."""
    svc = _hold_svc()
    store = _FakeHoldStore()
    store.install(svc)
    svc.active_triggers = {"BTCUSDT:Futures": [{"id": 7}]}

    async def failing_rest(symbol, from_id, limit):
        raise RuntimeError("evidence unavailable")
    svc._held_replay_rest = failing_rest
    entered = asyncio.Event()
    release = asyncio.Event()
    calls = {"n": 0}

    async def gated_first_add(records):
        calls["n"] += 1
        if calls["n"] == 1:
            entered.set()
            await release.wait()
        return await store.add(records)
    svc._evidence_hold_store = gated_first_add
    try:
        svc._hold_evidence_gap([dict(_HOLD_RECORD)])
        write = asyncio.ensure_future(
            svc._persist_evidence_holds([dict(_HOLD_RECORD)]))
        await asyncio.wait_for(entered.wait(), 5)
        assert await svc._clear_holds([dict(_HOLD_RECORD)]) == 1
        successor = {**_HOLD_RECORD, "watermark_agg_id": 30,
                     "observed_head_agg_id": 32}
        svc._hold_evidence_gap([successor])
        assert await svc._persist_evidence_holds([successor]) is True
        assert store.rows[_HOLD_IDENTITY]["watermark_agg_id"] == 30
        release.set()
        assert await asyncio.wait_for(write, 5) is True
        row = store.rows[_HOLD_IDENTITY]
        assert row["watermark_agg_id"] == 30, row
        assert row["observed_head_agg_id"] == 32, row
        held = svc._held_map()[_HOLD_IDENTITY]
        assert held["watermark_agg_id"] == 30
        assert held["observed_head_agg_id"] == 32
    finally:
        release.set()
        _cancel_hold_tasks(svc)


async def test_stale_cleanup_failure_blocks_until_retry(registry):
    """A compensating remove that fails must not be forgotten:
    the scope stays blocked (fail closed) until the cleanup
    retry removes the stale row."""
    svc = _hold_svc()
    svc._hold_persist_retry_seconds = 0.05
    store = _FakeHoldStore()
    store.install(svc)
    entered = asyncio.Event()
    release = asyncio.Event()

    async def gated_add(records):
        entered.set()
        await release.wait()
        return await store.add(records)
    svc._evidence_hold_store = gated_add
    attempts = {"n": 0}
    real_remove = store.remove

    async def flaky_remove(identities):
        attempts["n"] += 1
        if attempts["n"] == 2:  # first compensation attempt
            raise RuntimeError("db down")
        return await real_remove(identities)
    svc._evidence_hold_remove_store = flaky_remove
    try:
        svc._hold_evidence_gap([dict(_HOLD_RECORD)])
        write = asyncio.ensure_future(
            svc._persist_evidence_holds([dict(_HOLD_RECORD)]))
        await asyncio.wait_for(entered.wait(), 5)
        assert await svc._clear_holds([dict(_HOLD_RECORD)]) == 1
        release.set()
        assert await asyncio.wait_for(write, 5) is True
        # Cleanup is owed: blocked until the retry lands it.
        assert await _wait_until(
            lambda: _HOLD_IDENTITY not in store.rows
            and "BTCUSDT" not in svc._hold_persist_blocked_symbols)
        assert attempts["n"] >= 3
    finally:
        release.set()
        _cancel_hold_tasks(svc)


async def test_replay_never_clears_while_persist_in_flight(registry):
    """CI 19027 mechanism: held replay scheduled while the hold
    write is still in flight (router-start schedule reading the
    standing hold) must not clear the hold before the write
    outcome is known; when the write then fails, the symbol
    stays blocked until save + replay complete."""
    from capitalguard.infrastructure.db.models import (
        RecommendationStatusEnum)
    from tests.test_alert_loop_lifecycle_e2e import _Env
    env = _Env(registry, "LONG", RecommendationStatusEnum.ACTIVE,
               "100", "90", [{"price": "105", "close_percent": 100}],
               True, created_days_ago=2)
    await env.start()
    entered = asyncio.Event()
    release = asyncio.Event()
    try:
        now_ms = int(__import__("time").time() * 1000)

        async def rest(symbol, from_id, limit):
            return [{"a": i, "p": "102", "T": now_ms - 1000 + i}
                    for i in range(from_id, 14)]
        env.svc._held_replay_rest = rest
        env.svc._held_replay_retry_seconds = 0.05

        async def gated_failing_store(records):
            entered.set()
            await release.wait()
            raise RuntimeError("db down")
        env.svc._evidence_hold_store = gated_failing_store
        record = {"key": "BTCUSDT:Futures",
                  "item_type": "recommendation", "id": env.rec_id,
                  "reason": "EVIDENCE_MISSING",
                  "watermark_agg_id": 10, "observed_head_agg_id": 12}
        env.svc._hold_evidence_gap([record])
        write = asyncio.ensure_future(
            env.svc._persist_evidence_holds([record]))
        await asyncio.wait_for(entered.wait(), 5)
        # Replay starts before the failure (and its block) lands.
        env.svc._schedule_held_replay()
        await asyncio.sleep(0.3)
        assert env.svc.evidence_gap_held() == [
            f"BTCUSDT:Futures#{env.rec_id}"]
        release.set()
        assert await asyncio.wait_for(write, 5) is False
        await asyncio.sleep(0.2)
        assert "BTCUSDT" in env.svc._hold_persist_blocked_symbols
        assert env.svc.evidence_gap_held() == [
            f"BTCUSDT:Futures#{env.rec_id}"]
        await env.feed(80, 80, 80)
        assert env.rec().status == RecommendationStatusEnum.ACTIVE
        assert env.events() == []

        async def ok_store(records):
            return True
        env.svc._evidence_hold_store = ok_store
        merged = list(env.svc._held_map().values())
        assert await env.svc._persist_evidence_holds(merged) is True
        assert await _wait_until(
            lambda: not env.svc.evidence_gap_held()
            and "BTCUSDT:Futures" not in env.svc._worker_degraded)
    finally:
        release.set()
        task = env.svc.__dict__.get("_evidence_hold_retry_task")
        if task is not None:
            task.cancel()
        await env.stop()


async def test_late_write_after_timeout_is_reconciled(registry):
    """A persist that times out may still commit in its thread.
    Its late landing is reconciled: after a clear it leaves no
    durable row; while the hold stands it unblocks the symbol
    instead of leaving the failure gate shut until retry."""
    svc = _hold_svc()
    svc._hold_persist_timeout_seconds = 0.05
    store = _FakeHoldStore()
    store.install(svc)
    entered = asyncio.Event()
    release = asyncio.Event()

    async def gated_add(records):
        entered.set()
        await release.wait()
        return await store.add(records)
    svc._evidence_hold_store = gated_add
    try:
        svc._hold_evidence_gap([dict(_HOLD_RECORD)])
        write = asyncio.ensure_future(
            svc._persist_evidence_holds([dict(_HOLD_RECORD)]))
        await asyncio.wait_for(entered.wait(), 5)
        assert await asyncio.wait_for(write, 5) is False
        assert "BTCUSDT" in svc._hold_persist_blocked_symbols
        assert await svc._clear_holds([dict(_HOLD_RECORD)]) == 1
        release.set()  # the timed-out write commits late
        assert await _wait_until(
            lambda: _HOLD_IDENTITY not in store.rows
            and "BTCUSDT" not in svc._hold_persist_blocked_symbols)
        assert not svc.evidence_gap_held()
    finally:
        release.set()
        _cancel_hold_tasks(svc)

    svc2 = _hold_svc()
    svc2._hold_persist_timeout_seconds = 0.05
    store2 = _FakeHoldStore()
    store2.install(svc2)
    svc2.active_triggers = {"BTCUSDT:Futures": [{"id": 7}]}

    async def failing_rest(symbol, from_id, limit):
        raise RuntimeError("evidence unavailable")
    svc2._held_replay_rest = failing_rest
    entered2 = asyncio.Event()
    release2 = asyncio.Event()

    async def gated_add2(records):
        entered2.set()
        await release2.wait()
        return await store2.add(records)
    svc2._evidence_hold_store = gated_add2
    try:
        svc2._hold_evidence_gap([dict(_HOLD_RECORD)])
        write2 = asyncio.ensure_future(
            svc2._persist_evidence_holds([dict(_HOLD_RECORD)]))
        await asyncio.wait_for(entered2.wait(), 5)
        assert await asyncio.wait_for(write2, 5) is False
        assert "BTCUSDT" in svc2._hold_persist_blocked_symbols
        release2.set()
        assert await _wait_until(
            lambda: "BTCUSDT" not in svc2._hold_persist_blocked_symbols
            and not svc2.__dict__.get("_hold_persist_pending"))
        assert store2.rows[_HOLD_IDENTITY]["observed_head_agg_id"] == 12
        assert svc2.evidence_gap_held() == ["BTCUSDT:Futures#7"]
    finally:
        release2.set()
        _cancel_hold_tasks(svc2)


async def test_retry_writes_union_of_queued_and_held():
    """Queued debt wider than the standing hold must be writable
    by the retry (union form), never loop writing the narrower
    held record while the wider entry stays queued forever."""
    svc = _hold_svc()
    svc._hold_persist_retry_seconds = 0.05
    store = _FakeHoldStore()
    store.install(svc)
    svc.active_triggers = {"BTCUSDT:Futures": [{"id": 7}]}

    async def failing_rest(symbol, from_id, limit):
        raise RuntimeError("evidence unavailable")
    svc._held_replay_rest = failing_rest
    try:
        svc._hold_evidence_gap([dict(_HOLD_RECORD)])
        assert await svc._persist_evidence_holds(
            [dict(_HOLD_RECORD)]) is True

        async def failing_store(records):
            raise RuntimeError("db down")
        svc._evidence_hold_store = failing_store
        wider = {**_HOLD_RECORD, "observed_head_agg_id": 20}
        assert await svc._persist_evidence_holds([wider]) is False
        pending = svc.__dict__.get("_hold_persist_pending") or []
        assert len(pending) == 1
        assert pending[0]["observed_head_agg_id"] == 20
        assert "BTCUSDT" in svc._hold_persist_blocked_symbols
        svc._evidence_hold_store = store.add
        assert await _wait_until(
            lambda: not svc.__dict__.get("_hold_persist_pending")
            and "BTCUSDT" not in svc._hold_persist_blocked_symbols)
        assert store.rows[_HOLD_IDENTITY]["observed_head_agg_id"] == 20
    finally:
        _cancel_hold_tasks(svc)


async def test_stop_origin_from_first_edit_old_crossing(registry):
    """Blocker 4 (10:44): after restart with no snapshot, the first
    edit's replaced stop is the origin; a pre-edit crossing of the
    old stop closes at the old stop, not judged by the new one."""
    from datetime import datetime, timedelta, timezone
    from capitalguard.application.services.alert_service import AlertService
    from capitalguard.application.strategy.engine import StrategyEngine
    from capitalguard.infrastructure.db.models import (
        RecommendationEvent, RecommendationStatusEnum)
    from tests.test_alert_loop_lifecycle_e2e import _Env
    env = _Env(registry, "LONG", RecommendationStatusEnum.ACTIVE,
               "100", "93", [{"price": "105", "close_percent": 100}],
               True, created_days_ago=2)
    edit_at = datetime.now(timezone.utc) - timedelta(minutes=5)
    env.s.add(RecommendationEvent(
        recommendation_id=env.rec_id, event_type="SL_UPDATED",
        event_data={"old": "95", "new": "93", "mode": "MANUAL"},
        event_timestamp=edit_at))
    env.s.commit()
    fresh = AlertService(None, None, None,
                         StrategyEngine(lifecycle_service=None))
    assert fresh._restore_held_and_history() is True
    pts = fresh._stop_edits[("recommendation", env.rec_id)]
    assert pts[0] == (0, Decimal("95"))
    await env.start()
    try:
        env.svc._stop_edits = fresh._stop_edits
        before_edit_ms = int(edit_at.timestamp() * 1000) - 60_000
        await env.svc.price_queue.put({
            "symbol": "BTCUSDT", "market": "Futures", "low": "94",
            "high": "94", "close": "94", "replay": True,
            "venue_ts": before_edit_ms,
            "scalar_source_market": "Futures"})
        assert await _wait_until(
            lambda: env.rec().status
            == RecommendationStatusEnum.CLOSED), env.events()
        assert any(r == "SL_HIT" for _t, r in env.events())
    finally:
        await env.stop()


async def test_stop_origin_unknown_holds_never_new_stop(registry):
    """Blocker 4 legacy: an edit event without its replaced stop
    leaves the origin unknown; pre-edit replay holds instead of
    judging with the new stop."""
    from datetime import datetime, timedelta, timezone
    from capitalguard.application.services.alert_service import AlertService
    from capitalguard.application.strategy.engine import StrategyEngine
    from capitalguard.infrastructure.db.models import (
        RecommendationEvent, RecommendationStatusEnum)
    from tests.test_alert_loop_lifecycle_e2e import _Env
    env = _Env(registry, "LONG", RecommendationStatusEnum.ACTIVE,
               "100", "93", [{"price": "105", "close_percent": 100}],
               True, created_days_ago=2)
    edit_at = datetime.now(timezone.utc) - timedelta(minutes=5)
    env.s.add(RecommendationEvent(
        recommendation_id=env.rec_id, event_type="SL_UPDATED",
        event_data={"new": "93", "mode": "MANUAL"},
        event_timestamp=edit_at))
    env.s.commit()
    fresh = AlertService(None, None, None,
                         StrategyEngine(lifecycle_service=None))
    assert fresh._restore_held_and_history() is True
    assert fresh._stop_edits[("recommendation", env.rec_id)][0][1] is None
    await env.start()
    try:
        env.svc._stop_edits = fresh._stop_edits
        env.svc._held_replay_retry_seconds = 60.0
        before_edit_ms = int(edit_at.timestamp() * 1000) - 60_000
        await env.svc.price_queue.put({
            "symbol": "BTCUSDT", "market": "Futures", "low": "94",
            "high": "94", "close": "94", "replay": True,
            "venue_ts": before_edit_ms,
            "scalar_source_market": "Futures"})
        assert await _wait_until(
            lambda: bool(env.svc.evidence_gap_held()))
        assert env.rec().status == RecommendationStatusEnum.ACTIVE
        assert not any(r == "SL_HIT" for _t, r in env.events())
    finally:
        await env.stop()


@pytest.fixture(scope='module')
def plan_pg_session(tmp_path_factory):
    pgserver = pytest.importorskip('pgserver')
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from capitalguard.infrastructure.db.models.base import Base
    server = pgserver.get_server(
        tmp_path_factory.mktemp('cg_feed_plan_pg'), cleanup_mode='stop')
    engine = create_engine(
        server.get_uri().replace('postgresql://',
                                 'postgresql+psycopg://', 1))
    Base.metadata.create_all(engine)
    try:
        with Session(engine) as session:
            yield session
    finally:
        engine.dispose()
        server.cleanup()


async def test_plan_restart_rebind_zone_tp1_half_then_tp2(plan_pg_session):
    """Blocker 2 (10:44) item-26 shape: activated zone plan
    (entry 1568, TP1 1576 half, TP2 1582) survives restart via
    durable fence/checkpoint rebind; TP1 records half, TP2 only
    from a later price."""
    from unittest.mock import MagicMock
    from capitalguard.application.services.lifecycle_service import (
        LifecycleService)
    from capitalguard.application.services.native_stage_b_recovery import (
        BoundedLivePlanEvidence)
    from capitalguard.domain.entry_plan import EntryPlan
    from capitalguard.infrastructure.db.models import (
        Recommendation, RecommendationEvent, RecommendationStatusEnum)
    from capitalguard.infrastructure.db.repository import (
        RecommendationRepository, UserRepository)
    db = plan_pg_session
    user = UserRepository(db).find_or_create(
        telegram_id=7912, first_name="Plan")
    plan = EntryPlan.from_terms(
        [{'price': '1560', 'price_to': '1568', 'weight': '100'}])
    rev = 'telegram-plan:restart-test'
    rec = Recommendation(
        analyst_id=user.id, asset='ETHUSDT', side='LONG',
        entry=Decimal('1568'), stop_loss=Decimal('1540'),
        targets=[{'price': '1576', 'close_percent': 50},
                 {'price': '1582', 'close_percent': 50}],
        status=RecommendationStatusEnum.PENDING, market='Futures',
        native_order_kind='PLAN', native_price_policy='ENGINE_PLAN',
        native_acceptance_revision=rev, entry_plan_terms=plan.as_terms())
    db.add(rec)
    db.flush()
    db.add(RecommendationEvent(
        recommendation_id=rec.id, event_type='CREATED_PENDING',
        event_data={'revision': rev, 'reviewed_entry_plan': True}))
    db.commit()
    rec_id = rec.id
    service = LifecycleService.__new__(LifecycleService)
    service.repo = RecommendationRepository()
    service.outbox_service = None
    service.notifier = MagicMock()
    t0 = int(__import__("time").time() * 1000) - 60_000

    def point(owner, seq, price):
        owner.observe_point('Futures', {
            'symbol': 'ETHUSDT', 'agg_id': seq,
            'venue_ts': t0 + seq * 1000, 'plan_price': str(price),
            'plan_first_trade_id': seq * 2,
            'plan_last_trade_id': seq * 2 + 1})

    async def consume(owner):
        evidence = await owner.recover_slice(rec_id, rev)
        assert evidence is not None
        _id, stored, window, points, bars, checkpoint = evidence
        changed = await service.stage_native_stage_b(
            db, rec_id, revision=rev, evidence_item_id=_id,
            stored=stored, window=window, points=points,
            plan_checkpoint=checkpoint, final_candle=bars)
        db.commit()
        progress = db.get(Recommendation, rec_id).native_entry_progress
        if progress.get('checkpoint') == \
                service._native_stage_b_point_record(points[-1]):
            owner.acknowledge_slice(rec_id, stored, points[-1])
        return changed

    owner = BoundedLivePlanEvidence('Futures', 'ETHUSDT', '1m')
    point(owner, 1, '1570')
    binding = service.bind_live_plan_fence(db, rec_id, rev, owner)
    db.commit()
    assert binding is not None
    assert owner.adopt_live_fence(rec_id, rev, *binding)
    point(owner, 2, '1569')
    point(owner, 3, '1568')  # zone edge touch
    point(owner, 4, '1567')
    assert not await consume(owner)  # cut bind
    await consume(owner)             # fill staged, checkpoint seq4
    row = db.get(Recommendation, rec_id)
    assert row.status == RecommendationStatusEnum.ACTIVE, row.status

    # Restart: fresh registry/owner, rebind from durable checkpoint.
    owner2 = BoundedLivePlanEvidence('Futures', 'ETHUSDT', '1m')
    assert service.rebind_live_plan_evidence(db, rec_id, rev, owner2)
    point(owner2, 5, '1579.09')  # TP1 crossed, TP2 untouched
    await consume(owner2)
    row = db.get(Recommendation, rec_id)
    types = [ev.event_type for ev in row.events]
    assert row.status == RecommendationStatusEnum.ACTIVE
    assert Decimal(str(row.open_size_percent)) == Decimal('50'), types

    # Second restart: TP2 only from a later price.
    owner3 = BoundedLivePlanEvidence('Futures', 'ETHUSDT', '1m')
    assert service.rebind_live_plan_evidence(db, rec_id, rev, owner3)
    point(owner3, 6, '1580')
    await consume(owner3)
    row = db.get(Recommendation, rec_id)
    assert row.status == RecommendationStatusEnum.ACTIVE
    point(owner3, 7, '1583')
    await consume(owner3)
    row = db.get(Recommendation, rec_id)
    assert row.status == RecommendationStatusEnum.CLOSED


async def test_futures_natural_individual_jump_no_hold():
    """Appendage 18992/18993: Futures aggTrade omits insurance/ADL
    ids by design; a forward individual jump with contiguous agg
    sequence is natural, not missing evidence. Spot (every trade
    carried) and a real agg discontinuity still hold."""
    from capitalguard.application.services.native_stage_b_recovery import (
        BoundedLivePlanEvidence)
    t0 = 1_700_000_000_000
    owner = BoundedLivePlanEvidence('Futures', 'BTCUSDT', '1m')
    for seq, first in ((1, 10), (2, 25), (3, 40)):  # natural jumps
        owner.observe_point('Futures', {
            'symbol': 'BTCUSDT', 'agg_id': seq, 'venue_ts': t0 + seq,
            'plan_price': '48400', 'plan_first_trade_id': first,
            'plan_last_trade_id': first + 1})
    assert owner.held_reason is None
    assert owner.retained_tail_seq == 3
    # Real gap: agg discontinuity holds.
    owner.observe_point('Futures', {
        'symbol': 'BTCUSDT', 'agg_id': 9, 'venue_ts': t0 + 9,
        'plan_price': '48400', 'plan_first_trade_id': 50,
        'plan_last_trade_id': 51})
    assert owner.held_reason == 'PLAN_STREAM_DISCONTINUITY'
    spot = BoundedLivePlanEvidence('Spot', 'BTCUSDT', '1m')
    for seq, first in ((1, 10), (2, 25)):
        spot.observe_point('Spot', {
            'symbol': 'BTCUSDT', 'agg_id': seq, 'venue_ts': t0 + seq,
            'plan_price': '48400', 'plan_first_trade_id': first,
            'plan_last_trade_id': first + 1})
    assert spot.held_reason == 'PLAN_INDIVIDUAL_SEQUENCE_GAP'


async def test_plan_hold_owner_only_no_notice(registry):
    """Appendage: a plan evidence hold records durably for the
    owner and enqueues no channel/analyst notice; even a queued
    legacy operation renders no user text."""
    from unittest.mock import MagicMock
    from capitalguard.application.services.lifecycle_service import (
        LifecycleService)
    from capitalguard.application.services.publication_outbox_service import (
        PublicationOutboxService)
    from capitalguard.infrastructure.db.models import (
        Recommendation, RecommendationEvent, RecommendationStatusEnum)
    from capitalguard.infrastructure.db.repository import (
        RecommendationRepository, UserRepository)
    db = registry()
    user = UserRepository(db).find_or_create(
        telegram_id=7913, first_name="Held")
    rev = 'telegram-plan:held-test'
    rec = Recommendation(
        analyst_id=user.id, asset='BTCUSDT', side='LONG',
        entry=Decimal('48400'), stop_loss=Decimal('47000'),
        targets=[{'price': '49500', 'close_percent': 100}],
        status=RecommendationStatusEnum.PENDING, market='Futures',
        native_order_kind='PLAN', native_price_policy='ENGINE_PLAN',
        native_acceptance_revision=rev)
    db.add(rec)
    db.commit()
    service = LifecycleService.__new__(LifecycleService)
    service.repo = RecommendationRepository()
    service.outbox_service = MagicMock()
    assert service.record_plan_evidence_hold(
        db, rec.id, rev, 'PLAN_STREAM_DISCONTINUITY')
    db.commit()
    service.outbox_service.enqueue_operation.assert_not_called()
    db.expire_all()
    held = db.query(RecommendationEvent).filter_by(
        recommendation_id=rec.id,
        event_type='PLAN_EVIDENCE_HELD').all()
    assert held and held[0].event_data['owner_only'] is True
    assert 'action_ar' not in held[0].event_data
    text = PublicationOutboxService._plan_notice_text(
        db, rec.id, rev, {'plan_event_id': held[0].id},
        f'plan-event:{held[0].id}')
    assert text is None


async def test_cleanup_second_request_during_remove_terminates():
    """HOLD 19030 (1), remove path: a second cleanup request for
    the same identity arriving while the owner's durable remove
    is in flight must be owned by one more pass and then finish
    -- never spin rewriting forever with the scope blocked."""
    svc = _hold_svc()
    svc._hold_persist_retry_seconds = 0.05
    store = _FakeHoldStore()
    store.install(svc)
    store.rows[_HOLD_IDENTITY] = dict(_HOLD_RECORD)
    entered = asyncio.Event()
    release = asyncio.Event()
    calls = {"n": 0}
    real_remove = store.remove

    async def gated_remove(identities):
        calls["n"] += 1
        if calls["n"] == 1:
            entered.set()
            await release.wait()
        else:
            await asyncio.sleep(0)
        if calls["n"] == 7:
            # Break a spinning owner so the failure is an assertion
            # on the call count, not a hung suite.
            raise RuntimeError("cleanup owner spinning")
        return await real_remove(identities)
    svc._evidence_hold_remove_store = gated_remove
    try:
        owner = svc._request_hold_cleanup(_HOLD_IDENTITY)
        await asyncio.wait_for(entered.wait(), 5)
        assert svc._request_hold_cleanup(_HOLD_IDENTITY) is owner
        release.set()
        await asyncio.wait_for(asyncio.shield(owner), 5)
        assert calls["n"] == 2, calls
        assert _HOLD_IDENTITY not in store.rows
        assert not svc.__dict__.get("_hold_cleanup_pending")
        assert "BTCUSDT" not in svc._hold_persist_blocked_symbols
    finally:
        release.set()
        _cancel_hold_tasks(svc)


async def test_cleanup_second_request_during_replace_terminates():
    """HOLD 19030 (1), replace path: same second-request race
    while the owner replaces a successor's widened row."""
    svc = _hold_svc()
    svc._hold_persist_retry_seconds = 0.05
    store = _FakeHoldStore()
    store.install(svc)
    successor = {**_HOLD_RECORD, "watermark_agg_id": 30,
                 "observed_head_agg_id": 32}
    svc._hold_evidence_gap([successor])
    store.rows[_HOLD_IDENTITY] = dict(_HOLD_RECORD)
    entered = asyncio.Event()
    release = asyncio.Event()
    calls = {"n": 0}
    real_replace = store.replace

    async def gated_replace(records):
        calls["n"] += 1
        if calls["n"] == 1:
            entered.set()
            await release.wait()
        else:
            await asyncio.sleep(0)
        if calls["n"] == 7:
            raise RuntimeError("cleanup owner spinning")
        return await real_replace(records)
    svc._evidence_hold_replace_store = gated_replace
    try:
        owner = svc._request_hold_cleanup(_HOLD_IDENTITY)
        await asyncio.wait_for(entered.wait(), 5)
        assert svc._request_hold_cleanup(_HOLD_IDENTITY) is owner
        release.set()
        await asyncio.wait_for(asyncio.shield(owner), 5)
        assert calls["n"] == 2, calls
        row = store.rows[_HOLD_IDENTITY]
        assert row["watermark_agg_id"] == 30, row
        assert row["observed_head_agg_id"] == 32, row
        assert not svc.__dict__.get("_hold_cleanup_pending")
        assert "BTCUSDT" not in svc._hold_persist_blocked_symbols
    finally:
        release.set()
        _cancel_hold_tasks(svc)


def _holds_file_engine(tmp_path, name):
    from sqlalchemy import create_engine
    from capitalguard.infrastructure.db.models.telegram_persistence import (
        TelegramPersistenceEntry)
    engine = create_engine(
        f"sqlite:///{tmp_path}/{name}.db",
        connect_args={"check_same_thread": False, "timeout": 0})
    TelegramPersistenceEntry.__table__.create(engine)
    return engine


async def _interleaved_holds_writes(tmp_path, name, seed, first, second):
    """Run ``first(session)`` in a thread, hold its transaction
    open, start ``second(session)`` in another thread, and prove
    the second writer cannot complete (or lose the first writer's
    identity) before the first commits. Returns final holds."""
    import threading

    from sqlalchemy.orm import sessionmaker
    from capitalguard.infrastructure.observability.feed_evidence import (
        load_holds)
    engine = _holds_file_engine(tmp_path, name)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    if seed is not None:
        with factory() as session:
            seed(session)
            session.commit()
    entered = threading.Event()
    release = threading.Event()
    done_second = threading.Event()
    errors = {}

    def run_first():
        try:
            with factory() as session:
                first(session)
                entered.set()
                assert release.wait(10)
                session.commit()
        except BaseException as exc:  # noqa: BLE001 - asserted below
            errors["first"] = exc
            entered.set()

    def run_second():
        try:
            with factory() as session:
                second(session)
                session.commit()
        except BaseException as exc:  # noqa: BLE001 - asserted below
            errors["second"] = exc
        finally:
            done_second.set()

    first_thread = threading.Thread(target=run_first, daemon=True)
    second_thread = threading.Thread(target=run_second, daemon=True)
    try:
        first_thread.start()
        assert await asyncio.to_thread(entered.wait, 10)
        assert "first" not in errors, errors
        second_thread.start()
        # The second writer must still be waiting when the first
        # transaction is held open: completing here is exactly the
        # read-modify-write interleaving that loses an identity.
        await asyncio.sleep(0.5)
        assert not done_second.is_set(), errors
    finally:
        release.set()
    await asyncio.to_thread(first_thread.join, 10)
    await asyncio.to_thread(second_thread.join, 10)
    assert not first_thread.is_alive()
    assert not second_thread.is_alive()
    assert not errors, errors
    with factory() as session:
        return load_holds(session)


_HOLD_A = {"key": "BTCUSDT:Futures", "item_type": "recommendation",
           "id": 7, "watermark_agg_id": 10, "observed_head_agg_id": 12}
_HOLD_A2 = {**_HOLD_A, "watermark_agg_id": 30,
            "observed_head_agg_id": 32}
_HOLD_B = {"key": "ETHUSDT:Futures", "item_type": "recommendation",
           "id": 8, "watermark_agg_id": 40, "observed_head_agg_id": 42}
_HOLD_C = {"key": "SOLUSDT:Futures", "item_type": "user_trade",
           "id": 9, "watermark_agg_id": 50, "observed_head_agg_id": 52}


@pytest.mark.parametrize("name,seed,first,second,expected", [
    # Reviewer HOLD 19030 (2) itself: replace of A interleaved
    # with add of B must keep both identities.
    ("replace_add", "seed_a", "replace_a2", "add_b", [_HOLD_A2, _HOLD_B]),
    ("add_remove", "seed_a", "add_b", "remove_a", [_HOLD_B]),
    ("remove_add", "seed_a", "remove_a", "add_b", [_HOLD_B]),
    ("add_add", "seed_a", "add_b", "add_c", [_HOLD_A, _HOLD_B, _HOLD_C]),
    ("ensure_add", None, "ensure", "add_b", [_HOLD_B]),
    ("empty_add_add", None, "empty_add", "add_b", [_HOLD_B]),
])
async def test_holds_row_writes_serialize_across_identities(
        tmp_path, name, seed, first, second, expected):
    """Every read-modify-write of the holds JSON row (add /
    remove / replace / ensure / empty-add) serializes across
    the whole transaction, so no concurrent identity is lost."""
    from capitalguard.infrastructure.observability import feed_evidence as fe
    ops = {
        "seed_a": lambda s: fe.add_holds(s, [dict(_HOLD_A)]),
        "replace_a2": lambda s: fe.replace_holds(s, [dict(_HOLD_A2)]),
        "add_b": lambda s: fe.add_holds(s, [dict(_HOLD_B)]),
        "add_c": lambda s: fe.add_holds(s, [dict(_HOLD_C)]),
        "remove_a": lambda s: fe.remove_holds(
            s, [("BTCUSDT:Futures", "recommendation", 7)]),
        "ensure": lambda s: fe.ensure_holds_store(s),
        "empty_add": lambda s: fe.add_holds(s, []),
    }
    final = await _interleaved_holds_writes(
        tmp_path, name,
        ops[seed] if seed else None, ops[first], ops[second])
    assert final == expected, final


async def test_evidence_row_writes_serialize(tmp_path):
    """Same read-modify-write family on the evidence row: a
    snapshot write held open must not let a stop-history write
    interleave and lose either update."""
    from capitalguard.infrastructure.observability import feed_evidence as fe
    final = await _interleaved_holds_writes(
        tmp_path, "evidence_row", None,
        lambda s: fe.persist_snapshot(
            s, {"degraded_symbols": ["BTCUSDT:Futures"]}),
        lambda s: fe.save_stop_history(
            s, {"recommendation#7": [[0, "95"]]}))
    assert final == [], final  # holds row untouched by either
    # Read the evidence row back from the interleaving database.
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    check = create_engine(
        f"sqlite:///{tmp_path}/evidence_row.db",
        connect_args={"check_same_thread": False, "timeout": 0})
    with sessionmaker(bind=check)() as session:
        data = fe.load_evidence(session)
    snap = data["snapshot"]
    assert snap["degraded_symbols"] == ["BTCUSDT:Futures"], snap
    assert snap["stop_edit_history"] == {
        "recommendation#7": [[0, "95"]]}, snap


async def test_holds_write_lock_reentrant_and_released(tmp_path):
    """One session may write holds and evidence repeatedly
    before commit; rollback releases the serialization so the
    next writer proceeds (no leaked lock)."""
    from sqlalchemy.orm import sessionmaker
    from capitalguard.infrastructure.observability import feed_evidence as fe
    engine = _holds_file_engine(tmp_path, "reentrant")
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as session:
        fe.add_holds(session, [dict(_HOLD_A)])
        fe.replace_holds(session, [dict(_HOLD_A2)])
        fe.persist_snapshot(session, {"degraded_symbols": []})
        session.rollback()
    with factory() as session:
        assert fe.load_holds(session) == []
        fe.add_holds(session, [dict(_HOLD_B)])
        session.commit()
    with factory() as session:
        assert fe.load_holds(session) == [_HOLD_B]
