"""Authenticated read-only alert diagnostics: aggregates + ONE recommendation's cached trigger / worker state."""
import asyncio
import contextlib
import json
import threading
from decimal import Decimal
from unittest.mock import MagicMock

class _PS:
    """Fresh safe-side price for the BE guard (entry 1668 LONG fixture)."""
    async def get_binance_live_price(self, symbol, market="Futures"):
        return 1700.0

import pytest
from fastapi.testclient import TestClient

from capitalguard.application.services import alert_service as als
from capitalguard.application.services.alert_service import AlertService, RecommendationStatusEnum
from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.application.strategy.engine import StrategyEngine
from capitalguard.config import settings
from capitalguard.infrastructure.db.models import Recommendation
from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository
from capitalguard.interfaces.api.main import app
from capitalguard.interfaces.api.routers import diagnostics as diag_route

KEY = "ETHUSDT:Futures"
SERVICE_KEY = "diag-test-credential-0123456789abcdef-xyz"  # >= 32 chars
LOCAL = ("127.0.0.1", 50123)


class _Life:
    async def close_recommendation_async(self, **kw):
        return None


def _svc():
    svc = AlertService(_Life(), None, None, StrategyEngine(lifecycle_service=None))
    svc._triggers_lock = asyncio.Lock()
    svc._workers_lock = asyncio.Lock()
    return svc


def _trig(i=1, sl="1650", asset="ETHUSDT"):
    return {"id": i, "item_type": "recommendation", "user_id": "111", "status": RecommendationStatusEnum.ACTIVE, "side": "LONG",
            "entry": Decimal("1668"), "stop_loss": Decimal(sl), "targets": [{"price": Decimal("1673"), "close_percent": 100.0}],
            "asset": asset, "market": "Futures", "processed_events": {"ACTIVATED"}, "profit_stop_mode": "NONE",
            "profit_stop_active": False}


async def _tick(svc, key=KEY, low="1667.7", high="1668.2", symbol="ETHUSDT"):
    q = asyncio.Queue()
    q.put_nowait({"symbol": symbol, "market": "Futures", "low": low, "high": high, "close": low})
    t = asyncio.ensure_future(svc._symbol_worker(key, q))
    svc._symbol_workers[key] = t
    await asyncio.wait_for(q.join(), 5)
    return t


async def _stop(t):
    t.cancel()
    try:
        await t
    except asyncio.CancelledError:
        pass


def test_fresh_service_reports_nothing_built_and_a_stable_opaque_instance_id():
    svc = _svc()
    d = svc.diagnostics()
    assert d["index_generation"] == 0 and d["index_age_seconds"] is None and d["ticked_stalest_age_seconds"] is None
    assert len(d["instance_id"]) == 32 and d["instance_id"] == svc.diagnostics()["instance_id"]
    assert d["instance_id"] != _svc().diagnostics()["instance_id"]
    assert "process_id" not in d


def test_rebuild_bumps_generation_resets_age_and_records_trigger_load():
    svc = _svc()
    svc._apply_new_index({KEY: [_trig()]})
    d1 = svc.diagnostics(1)
    assert (d1["index_generation"], d1["index_recommendation_triggers"]) == (1, 1)
    r1 = d1["recommendation"]
    assert r1["trigger_loaded_generation"] == 1 and r1["trigger_loaded_via"] == "rebuild"
    svc._index_built_at -= 100
    assert svc.diagnostics()["index_age_seconds"] >= 100
    svc._apply_new_index({KEY: [_trig(sl="1668.834")], "BTCUSDT:Futures": [_trig(9, asset="BTCUSDT")]})
    d2 = svc.diagnostics(1)
    assert d2["index_generation"] == 2 and d2["index_age_seconds"] < 5
    assert d2["recommendation"]["cached_stop_loss"] == "1668.834"
    # A rebuild must NOT restamp a trigger that was already indexed: restamping
    # empties replay horizons computed for gaps that started before the rebuild.
    assert d2["recommendation"]["trigger_loaded_generation"] == 1
    # A trigger that first appears in this rebuild does get the rebuild's stamp.
    d9 = svc.diagnostics(9)
    assert d9["recommendation"]["trigger_loaded_generation"] == 2 and d9["recommendation"]["trigger_loaded_via"] == "rebuild"


def test_add_trigger_marks_loaded_via_add():
    svc = _svc()
    asyncio.run(svc.add_trigger_data(_trig(7)))
    r = svc.diagnostics(7)["recommendation"]
    assert r["found"] and r["trigger_loaded_via"] == "add"


def test_per_recommendation_view_carries_cached_values_and_evaluated_candle_and_ages():
    svc = _svc()
    svc._apply_new_index({KEY: [_trig(sl="1668.834")]})

    async def go():
        t = await _tick(svc)
        r = svc.diagnostics(1)["recommendation"]
        await _stop(t)
        return r, svc.diagnostics(1)["recommendation"]

    live, dead = asyncio.run(go())
    assert live["cached_entry"] == "1668" and live["cached_stop_loss"] == "1668.834" and live["cached_targets"] == ["1673"]
    assert live["processed_events"] == ["ACTIVATED"] and live["status"] == "ACTIVE" and live["side"] == "LONG"
    assert (live["last_candle_low"], live["last_candle_high"]) == ("1667.7", "1668.2")
    assert live["ticks_processed"] == 1 and live["worker_state"] == "alive"
    assert live["last_tick_started_age_seconds"] is not None and live["last_tick_finished_age_seconds"] is not None
    assert dead["worker_state"] == "finished"


def test_tick_finished_is_not_set_while_the_tick_is_still_being_dispatched():
    svc = _svc()
    svc._apply_new_index({KEY: [_trig(sl="1668.834")]})
    # Close dispatch runs in a worker thread with its own loop now:
    # an asyncio.Event set on this loop would never wake that waiter.
    gate = threading.Event()

    class _Slow(_Life):
        async def close_recommendation_async(self, **kw):
            await asyncio.to_thread(gate.wait)

    svc.lifecycle_service = _Slow()

    async def go():
        q = asyncio.Queue()
        q.put_nowait({"symbol": "ETHUSDT", "market": "Futures", "low": "1667.7", "high": "1668.2", "close": "1667.7"})
        t = asyncio.ensure_future(svc._symbol_worker(KEY, q))
        svc._symbol_workers[KEY] = t
        await asyncio.sleep(0.05)
        mid = svc.diagnostics(1)["recommendation"]
        gate.set()
        await asyncio.wait_for(q.join(), 5)
        end = svc.diagnostics(1)["recommendation"]
        await _stop(t)
        return mid, end

    mid, end = asyncio.run(go())
    assert mid["last_tick_started_age_seconds"] is not None and mid["last_tick_finished_age_seconds"] is None
    assert mid["ticks_processed"] == 0
    assert end["last_tick_finished_age_seconds"] is not None and end["ticks_processed"] == 1


def test_never_ticked_symbols_are_counted_apart_from_the_ticked_stalest_age():
    svc = _svc()
    svc._apply_new_index({KEY: [_trig()], "BTCUSDT:Futures": [_trig(2, asset="BTCUSDT")]})
    d = svc.diagnostics()
    assert d["never_ticked_symbols"] == 2 and d["ticked_stalest_age_seconds"] is None and d["workers_missing_now"] == 2

    async def go():
        t = await _tick(svc)
        d = svc.diagnostics()
        await _stop(t)
        return d

    d = asyncio.run(go())
    assert d["never_ticked_symbols"] == 1 and d["ticked_stalest_age_seconds"] is not None
    svc._worker_stats[KEY]["tick_finished"] -= 300
    assert svc.diagnostics()["ticked_stalest_age_seconds"] >= 300


def test_worker_lifecycle_counters_and_cleanup():
    svc = _svc()
    svc._apply_new_index({KEY: [_trig()]})

    async def go():
        tick = {"symbol": "ETHUSDT", "market": "Futures", "low": "1667.7", "high": "1668.2", "close": "1668"}
        await svc._dispatch_to_symbol(KEY, tick)
        queue, worker = svc._symbol_queues[KEY], svc._symbol_workers[KEY]
        await asyncio.wait_for(queue.join(), 2)
        assert svc.diagnostics()["workers_started"] == 1
        assert svc.diagnostics()["workers_cleaned"] == 0
        await svc._dispatch_to_symbol(KEY, tick)
        svc._apply_new_index({})  # row disappears after routing, before the next dequeue
        await asyncio.wait_for(worker, 2)
        await asyncio.wait_for(queue.join(), 2)
        assert KEY not in svc._symbol_workers and KEY not in svc._symbol_queues
        return svc.diagnostics()

    after = asyncio.run(go())
    assert after["workers_started"] == 1 and after["workers_cleaned"] == 1


def test_unknown_or_other_recommendations_are_never_described():
    svc = _svc()
    svc._apply_new_index({KEY: [_trig(1), _trig(2, sl="1600")]})
    assert svc.diagnostics(99)["recommendation"] == {"found": False}
    diag = svc.diagnostics(1)
    diag.pop("instance_id", None)  # a random uuid hex: it can contain "1600" by chance (~0.04% of runs), which made this test flaky
    text = json.dumps(diag)
    assert "1600" not in text and '"id": 2' not in text


def test_reading_does_not_mutate_state_or_block_writers():
    svc = _svc()
    svc._apply_new_index({KEY: [_trig()]})
    before = (svc._index_generation, dict(svc._worker_stats), dict(svc._trigger_loaded), svc._workers_started)
    for _ in range(3):
        svc.diagnostics(1)
    assert before == (svc._index_generation, dict(svc._worker_stats), dict(svc._trigger_loaded), svc._workers_started)
    assert svc._diag_lock.acquire(blocking=False)  # not left held
    svc._diag_lock.release()


# ---- route: service-key auth, public /ready unchanged ----

@pytest.fixture()
def route_state(monkeypatch):
    svc = _svc()
    svc._apply_new_index({KEY: [_trig(1, sl="1668.834")]})
    saved = getattr(app.state, "services", None)
    app.state.services = {"alert_service": svc}
    monkeypatch.setattr(settings, "ALERT_DIAG_KEY", SERVICE_KEY)
    monkeypatch.setattr(settings, "API_KEY", None)

    @contextlib.contextmanager
    def fake_scope():
        s = MagicMock()
        s.query.return_value.filter.return_value.first.return_value = (1,)
        yield s
    monkeypatch.setattr(diag_route, "session_scope", fake_scope)
    yield svc
    app.state.services = saved


URL = "/internal/alert-diagnostics"


def test_route_denies_without_or_with_wrong_key_and_503_when_unconfigured(route_state, monkeypatch):
    c = TestClient(app, client=LOCAL)
    assert c.get(URL).status_code == 401
    assert c.get(URL, headers={"Authorization": "Bearer wrong"}).status_code == 403
    assert c.get(URL, headers={"X-API-Key": SERVICE_KEY}).status_code == 401  # only the Bearer scheme is accepted
    monkeypatch.setattr(settings, "ALERT_DIAG_KEY", "")
    assert c.get(URL, headers={"Authorization": f"Bearer {SERVICE_KEY}"}).status_code == 503


def test_denied_responses_carry_no_state(route_state):
    r = TestClient(app, client=LOCAL).get(URL, params={"ref": "REC-X"}, headers={"Authorization": "Bearer wrong"})
    assert r.status_code == 403 and "index_generation" not in r.text and "cached" not in r.text


def test_route_with_key_returns_aggregates_and_only_the_requested_ref(route_state):
    c = TestClient(app, client=LOCAL)
    h = {"Authorization": f"Bearer {SERVICE_KEY}"}
    agg = c.get(URL, headers=h).json()
    assert agg["index_generation"] == 1 and "recommendation" not in agg
    one = c.get(URL, params={"ref": "REC-ABC"}, headers=h).json()
    assert one["recommendation"]["cached_stop_loss"] == "1668.834"


def test_route_unknown_ref_returns_found_false(route_state, monkeypatch):
    @contextlib.contextmanager
    def none_scope():
        s = MagicMock()
        s.query.return_value.filter.return_value.first.return_value = None
        yield s
    monkeypatch.setattr(diag_route, "session_scope", none_scope)
    r = TestClient(app, client=LOCAL).get(URL, params={"ref": "REC-NOPE"}, headers={"Authorization": f"Bearer {SERVICE_KEY}"})
    assert r.json()["recommendation"] == {"found": False}


def test_public_ready_carries_no_alert_diagnostics():
    import time
    from starlette.datastructures import State
    from capitalguard.interfaces.api import main as api

    # Exercise this contract even after another readiness check marked the
    # process blind. An actual tick makes this healthy fixture deterministic.
    now = time.monotonic()
    service = _svc()
    service._apply_new_index({KEY: [_trig(1, sl='1668.834')]})
    service.is_running = lambda: True
    service._symbol_last_tick[KEY] = now
    original_state = app.state
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(api, '_BOOT_MONO', now - api.FEED_BLIND_GRACE_SECONDS - 1)
        patch.setattr(api, '_BLIND_FIRST_SEEN', [now - api.FEED_BLIND_CONFIRM_SECONDS - 1])
        patch.setattr(api, '_BLIND_FIRST_SEEN_SPOT', [None])
        # Replace the State object; member-wise MonkeyPatch teardown does not
        # restore Starlette's dynamically stored attributes in all versions.
        patch.setattr(app, 'state', State({
            'ready': True, 'ptb_app': object(), 'runtime_status': 'ready',
            'degraded_tasks': set(), 'services': {'alert_service': service},
        }))
        response = TestClient(app, client=LOCAL).get('/ready')
    assert app.state is original_state
    assert response.status_code == 200, response.json()
    body = response.json()
    # Public /ready is a summary only (stage 4.3/4.4): no checks at all.
    assert set(body) == {'status', 'ai_service', 'build_commit', 'build_commit_state', 'ptb_persistence_backend'} and 'index_generation' not in json.dumps(body)


# ---- real wiring: breakeven move -> rebuild -> the cached stop is visible ----

@pytest.mark.asyncio
async def test_real_breakeven_move_then_rebuild_shows_cached_stop_matching_db(db_session, monkeypatch):
    @contextlib.contextmanager
    def sc():
        yield db_session
    monkeypatch.setattr(als, "session_scope", sc)
    monkeypatch.setattr(als, "independent_read_session", sc)  # reconcile reads use the independent session
    user = UserRepository(db_session).find_or_create(telegram_id=7703, first_name="A")
    rec = Recommendation(analyst_id=user.id, asset="ETHUSDT", side="LONG", entry=Decimal("1668"), stop_loss=Decimal("1650"),
                         targets=[{"price": "1673", "close_percent": 0}, {"price": "1678", "close_percent": 100}],
                         status=RecommendationStatusEnum.ACTIVE, market="Futures")
    db_session.add(rec)
    db_session.commit()
    repo = RecommendationRepository()
    svc = AlertService(_Life(), MagicMock(), repo, StrategyEngine(lifecycle_service=None))
    svc._triggers_lock = asyncio.Lock()
    svc._workers_lock = asyncio.Lock()
    life = LifecycleService(repo=repo, notifier=MagicMock())
    life.alert_service = svc
    svc.price_service = _PS()

    async def _no_reply(*a, **k):
        return None
    monkeypatch.setattr(life, "notify_reply", _no_reply)
    pending = []
    svc.schedule_rebuild_index = lambda: pending.append(1) or True
    await svc.build_triggers_index()
    assert svc.diagnostics(rec.id)["recommendation"]["cached_stop_loss"].startswith("1650")
    await life.move_sl_to_breakeven_async(rec.id, db_session)
    patched = svc.diagnostics(rec.id)["recommendation"]  # rebuild requested but not yet applied
    # hard/stop-index: the committed stop is patched into the cache immediately (was: stayed 1650 until the rebuild)
    assert pending and Decimal(patched["cached_stop_loss"]) == Decimal("1668.834")
    assert patched["trigger_loaded_generation"] == 1
    await svc.build_triggers_index()
    fresh = svc.diagnostics(rec.id)["recommendation"]
    assert Decimal(fresh["cached_stop_loss"]) == Decimal(str(rec.stop_loss)) == Decimal("1668.834")
    # The rebuild realigns the stop but preserves the original load stamp.
    assert fresh["trigger_loaded_generation"] == 1


def test_snapshot_blocks_concurrent_trigger_mutation_deterministic():
    """A loop-thread add/remove that lands in the middle of the snapshot must wait for it (no live-dict iteration)."""
    svc = _svc()
    svc._add_trigger_unsafe("AAAUSDT:Futures", _trig(1), 1, "recommendation")
    svc._add_trigger_unsafe("BBBUSDT:Futures", _trig(2), 2, "recommendation")
    outcome = {}

    class _Hooked(dict):
        def items(self):
            def gen():
                it = iter(dict.items(self))
                yield next(it)
                # mid-iteration: a second thread tries to mutate the dict like the loop thread would
                th = threading.Thread(target=lambda: svc._add_trigger_unsafe("CCCUSDT:Futures", _trig(3), 3, "recommendation"))
                th.start()
                th.join(0.3)
                outcome["mutated_during_snapshot"] = "CCCUSDT:Futures" in self
                outcome["thread"] = th
                yield from it
            return gen()

    svc.active_triggers = _Hooked(svc.active_triggers)
    snap = svc.diagnostics()
    outcome["thread"].join(2)
    assert outcome["mutated_during_snapshot"] is False
    assert not outcome["thread"].is_alive()
    assert "CCCUSDT:Futures" in svc.active_triggers


def test_snapshot_survives_concurrent_trigger_add_remove():
    """Stress companion: no RuntimeError from the snapshot while another thread adds and removes triggers."""
    svc = _svc()
    stop = threading.Event()
    errors = []

    def mutate():
        i = 0
        while not stop.is_set():
            i += 1
            svc._add_trigger_unsafe(f"S{i % 7}USDT:Futures", _trig(i), i, "recommendation")
            svc._remove_trigger_unsafe("recommendation", i)

    t = threading.Thread(target=mutate)
    t.start()
    try:
        for _ in range(4000):
            try:
                svc.diagnostics()
            except RuntimeError as exc:
                errors.append(type(exc).__name__)
                break
    finally:
        stop.set()
        t.join()
    assert errors == []


H = {"Authorization": f"Bearer {SERVICE_KEY}"}


def test_diag_key_too_short_is_treated_as_unconfigured(route_state, monkeypatch):
    monkeypatch.setattr(settings, "ALERT_DIAG_KEY", "short-key")
    assert TestClient(app, client=LOCAL).get(URL, headers={"Authorization": "Bearer short-key"}).status_code == 503


def test_non_loopback_peer_is_denied_even_with_the_right_key(route_state):
    for host in ("10.1.2.3", "203.0.113.9", "testclient"):
        r = TestClient(app, client=(host, 40000)).get(URL, headers=H)
        assert r.status_code == 403 and "index_generation" not in r.text


@pytest.mark.parametrize("hdr", ["X-Forwarded-For", "X-Real-IP", "Forwarded", "X-Forwarded-Host", "X-Forwarded-Proto"])
def test_forwarding_headers_deny_even_from_loopback_with_the_right_key(route_state, hdr):
    r = TestClient(app, client=LOCAL).get(URL, headers={**H, hdr: "127.0.0.1"})
    assert r.status_code == 403 and "index_generation" not in r.text


def test_forged_forwarded_for_from_remote_peer_cannot_pass(route_state):
    r = TestClient(app, client=("198.51.100.7", 1234)).get(URL, headers={**H, "X-Forwarded-For": "127.0.0.1"})
    assert r.status_code == 403


def test_api_key_does_not_unlock_diagnostics_and_diag_key_does_not_unlock_webapp(route_state, monkeypatch):
    monkeypatch.setattr(settings, "API_KEY", "a-completely-different-service-api-key-0000")
    c = TestClient(app, client=LOCAL)
    assert c.get(URL, headers={"Authorization": "Bearer a-completely-different-service-api-key-0000"}).status_code == 403
    monkeypatch.setattr(settings, "API_KEY", None)
    # webapp routes stay fail-closed (503) when only the diagnostics credential exists
    from capitalguard.interfaces.api.routers.webapp import require_core_service_key
    with pytest.raises(Exception) as ei:
        require_core_service_key(f"Bearer {SERVICE_KEY}")
    assert getattr(ei.value, "status_code", None) == 503


def test_unset_diag_key_denies_everything_with_503_and_no_state(route_state, monkeypatch):
    monkeypatch.setattr(settings, "ALERT_DIAG_KEY", None)
    r = TestClient(app, client=LOCAL).get(URL, headers=H)
    assert r.status_code == 503 and "index_generation" not in r.text
