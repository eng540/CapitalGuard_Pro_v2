"""Read-only /ready diagnostics: index generation/age/counts and per-symbol worker liveness, aggregate numbers only."""
import asyncio
import json
from decimal import Decimal

from fastapi.testclient import TestClient

from capitalguard.application.services.alert_service import AlertService, RecommendationStatusEnum
from capitalguard.application.strategy.engine import StrategyEngine
from capitalguard.interfaces.api.main import app

KEY = "ETHUSDT:Futures"


class _Life:
    async def close_recommendation_async(self, **kw):
        return None


def _svc():
    svc = AlertService(_Life(), None, None, StrategyEngine(lifecycle_service=None))
    svc._triggers_lock = asyncio.Lock()
    svc._workers_lock = asyncio.Lock()
    return svc


def _trig(sl="1650"):
    return {"id": 1, "item_type": "recommendation", "user_id": "111", "status": RecommendationStatusEnum.ACTIVE, "side": "LONG",
            "entry": Decimal("1668"), "stop_loss": Decimal(sl), "targets": [{"price": Decimal("1673"), "close_percent": 100.0}],
            "asset": "ETHUSDT", "market": "Futures", "processed_events": set(), "profit_stop_mode": "NONE",
            "profit_stop_active": False}


def test_empty_service_reports_nothing_built():
    d = _svc().diagnostics()
    assert d["index_generation"] == 0 and d["index_age_seconds"] is None
    assert d["worker_processed_ticks_total"] == 0 and d["worker_stalest_age_seconds"] is None
    assert d["symbols_without_live_worker"] == 0


def test_applied_rebuild_increments_generation_resets_age_and_counts():
    svc = _svc()
    svc._apply_new_index({KEY: [_trig()]})
    d1 = svc.diagnostics()
    assert (d1["index_generation"], d1["index_symbols"], d1["index_recommendation_triggers"], d1["index_user_trade_triggers"]) == (1, 1, 1, 0)
    svc._index_built_at -= 100  # age it
    assert svc.diagnostics()["index_age_seconds"] >= 100
    svc._apply_new_index({KEY: [_trig("1668.834")]})
    d2 = svc.diagnostics()
    assert d2["index_generation"] == 2 and d2["index_age_seconds"] < 5


def test_worker_processing_is_counted_per_symbol_and_missing_worker_is_flagged():
    svc = _svc()
    svc._apply_new_index({KEY: [_trig()]})
    assert svc.diagnostics()["symbols_without_live_worker"] == 1  # trigger symbol, no worker yet
    assert svc.diagnostics()["worker_stalest_age_seconds"] is None  # no tick processed yet

    async def go():
        q = asyncio.Queue()
        q.put_nowait({"symbol": "ETHUSDT", "market": "Futures", "low": "1667.7", "high": "1668.2", "close": "1667.9"})
        t = asyncio.ensure_future(svc._symbol_worker(KEY, q))
        svc._symbol_workers[KEY] = t
        await asyncio.wait_for(q.join(), 5)
        d = svc.diagnostics()
        t.cancel()
        try:
            await t
        except asyncio.CancelledError:
            pass
        return d, svc.diagnostics()

    live, dead = asyncio.run(go())
    assert live["worker_processed_ticks_total"] == 1 and live["symbols_without_live_worker"] == 0
    assert live["worker_stalest_age_seconds"] is not None and live["worker_stalest_age_seconds"] < 5
    assert dead["symbols_without_live_worker"] == 1  # a finished worker is visible


def test_stalest_age_grows_when_one_symbol_stops_while_another_ticks():
    svc = _svc()
    svc._apply_new_index({KEY: [_trig()], "BTCUSDT:Futures": [dict(_trig(), id=2, asset="BTCUSDT")]})
    svc._worker_stats[KEY] = [5, svc._index_built_at - 300]
    svc._worker_stats["BTCUSDT:Futures"] = [9, svc._index_built_at]
    assert svc.diagnostics()["worker_stalest_age_seconds"] >= 300


def test_output_contains_no_symbol_price_or_id_values():
    svc = _svc()
    svc._apply_new_index({KEY: [_trig("1668.834")]})
    text = json.dumps(svc.diagnostics())
    for needle in ("ETH", "USDT", "1668.", "1650", "Futures"):
        assert needle not in text, needle


def test_ready_exposes_diagnostics_from_a_real_service():
    svc = _svc()
    svc._apply_new_index({KEY: [_trig()]})
    svc.is_running = lambda: True
    saved = (app.state.ready, getattr(app.state, "ptb_app", None), getattr(app.state, "services", None),
             getattr(app.state, "runtime_status", None))
    try:
        app.state.ready, app.state.ptb_app, app.state.services, app.state.runtime_status = True, object(), {"alert_service": svc}, "ready"
        app.state.degraded_tasks.clear()
        body = TestClient(app).get("/ready").json()
    finally:
        app.state.ready, app.state.ptb_app, app.state.services, app.state.runtime_status = saved
    d = body["checks"]["alert_diagnostics"]
    assert d["index_generation"] == 1 and d["index_recommendation_triggers"] == 1
    assert "ETHUSDT" not in json.dumps(body)


def test_process_id_is_reported_so_multiple_server_processes_would_be_visible():
    import os
    assert _svc().diagnostics()["process_id"] == os.getpid()
