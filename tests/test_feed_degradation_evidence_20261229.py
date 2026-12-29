"""Feed degradation evidence survives restart; ops face names fields."""
from datetime import datetime, timezone

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from capitalguard.application.services.owner_operations import (
    _feed_error_face, feed_diagnosis_lines)
from capitalguard.infrastructure.db.models.base import Base
from capitalguard.infrastructure.db.models.telegram_persistence import (
    TelegramPersistenceEntry)  # noqa: F401  (registers the table)
from capitalguard.infrastructure.market.ws_client import BinanceWSClient
from capitalguard.infrastructure.observability.feed_evidence import (
    load_evidence, mark_graceful_shutdown, persist_snapshot,
    record_process_start)


def _session():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine, tables=[
        TelegramPersistenceEntry.__table__])
    return sessionmaker(bind=engine)()


FEED = {
    "degraded_symbols": ["BTCUSDT"],
    "streamer": {"clients": [{
        "market": "Futures", "connected": True, "reconnect_attempts": 0,
        "degraded_symbols": ["BTCUSDT"], "backfill_running": ["BTCUSDT"],
        "backfill_failures": {"BTCUSDT": 2},
        "resync_total_failures": {"BTCUSDT": 5},
        "last_ws_error": {"error_type": "ConnectionClosedError",
                          "close_code": 1006, "phase": "recv",
                          "at": datetime(2026, 12, 29, tzinfo=timezone.utc)},
        "last_backfill": {"symbol": "BTCUSDT", "outcome": "failure",
                          "error_type": "HTTPStatusError",
                          "http_status": 429, "venue_code": -1003,
                          "at": datetime(2026, 12, 29, tzinfo=timezone.utc)},
    }]},
}


def test_restart_preserves_previous_degradation_evidence():
    session = _session()
    first = record_process_start(session, build_commit="a" * 40)
    assert first["restart_reason"] == "first_record"
    persist_snapshot(session, FEED)
    # Ungraceful end: no marker, next start names it and keeps evidence.
    second = record_process_start(session, build_commit="b" * 40)
    assert second["restart_reason"] == \
        "ungraceful_end_host_crash_or_deploy"
    assert second["previous_snapshot"]["degraded_symbols"] == ["BTCUSDT"]
    client = second["previous_snapshot"]["clients"][0]
    assert client["resync_total_failures"] == {"BTCUSDT": 5}
    assert client["last_backfill"]["http_status"] == 429
    assert client["last_ws_error"]["phase"] == "recv"
    # Graceful end is named as planned.
    mark_graceful_shutdown(session)
    third = record_process_start(session)
    assert third["restart_reason"] == "graceful_shutdown"
    assert load_evidence(session)["graceful_shutdown"] is False


def test_ws_error_always_carries_phase_and_http_facts():
    client = BinanceWSClient.__new__(BinanceWSClient)
    client._record_ws_error(RuntimeError("x"))
    assert client._diag_last_ws_error["phase"] == "unknown"

    class _Response:
        status_code = 429

        def json(self):
            return {"code": -1003, "msg": "too much"}

    class _Exc(Exception):
        response = _Response()

    facts = BinanceWSClient._error_facts(_Exc())
    assert facts["http_status"] == 429
    assert facts["venue_code"] == -1003
    face = _feed_error_face({**facts, "phase": "unknown"})
    assert "رمز HTTP 429" in face
    assert "رمز المنصة -1003" in face
    assert "المرحلة غير مسماة" in face


def test_ops_face_renders_resync_totals_and_durable_evidence():
    feed = {
        "watched_keys": ["BTCUSDT"], "active_trigger_count": 1,
        "degraded_symbols": ["BTCUSDT"], "feed_blind": False,
        "feed_blind_state": "no", "uptime_seconds": 120,
        "last_tick_age_seconds": 1,
        "streamer": {"clients": [{
            "market": "Futures", "connected": True,
            "desired_symbols": ["BTCUSDT"],
            "verified_symbols": ["BTCUSDT"], "pending_subscribe": [],
            "resync_total_failures": {"BTCUSDT": 5},
            "last_ws_error": {"error_type": "ConnectionClosedError",
                              "close_code": 1006, "phase": "recv",
                              "at": datetime(2026, 12, 29,
                                             tzinfo=timezone.utc)},
            "last_backfill": {"symbol": "BTCUSDT", "outcome": "failure",
                              "error_type": "HTTPStatusError",
                              "http_status": 429, "venue_code": -1003,
                              "at": datetime(2026, 12, 29,
                                             tzinfo=timezone.utc)},
        }]},
        "durable_evidence": {
            "restart_reason": "ungraceful_end_host_crash_or_deploy",
            "current_process": {"started_at": "2026-12-29T08:19:46+00:00"},
            "previous_snapshot": {"degraded_symbols": ["BTCUSDT"]},
            "previous_snapshot_at": "2026-12-29T08:18:00+00:00",
        },
    }
    text = "\n".join(feed_diagnosis_lines(feed))
    assert "إخفاقات استرداد متراكمة في الحلقة" in text
    assert "BTCUSDT ×5" in text
    assert "رمز HTTP 429" in text
    assert "مرحلة الاستقبال" in text
    assert "انتهاء غير مخطط للعملية السابقة" in text
    assert "دليل تدهور العملية السابقة محفوظ" in text
