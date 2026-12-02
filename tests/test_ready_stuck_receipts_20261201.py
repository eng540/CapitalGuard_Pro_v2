from datetime import datetime, timedelta, timezone

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from capitalguard.interfaces.api import main as m
from capitalguard.infrastructure.db.models.historical_forwarding import HistoricalForwardReceipt as R


def _row(i, status, age_s, meta):
    return R(
        id=i, batch_id=1, receiver_chat_id=1, receiver_message_id=i, source_origin_type="X", content_hash=f"h{i}",
        validation_status=status, metadata_json=meta, created_at=datetime.now(timezone.utc) - timedelta(seconds=age_s),
    )


def test_count_only_old_auto_staged_receipts():
    e = create_engine("sqlite://")
    R.__table__.create(e)
    auto = {"intake_mode": "DIRECT_AUTO"}
    with Session(e) as s:
        s.add_all([
            _row(1, "STAGED", 900, auto),      # stuck
            _row(2, "STAGED", 60, auto),       # too recent
            _row(3, "INGESTED", 900, auto),    # finished
            _row(4, "STAGED", 900, {}),        # manual batch waits for the user by design
            _row(5, "STAGED", 5000, auto),     # stuck
            _row(6, "STAGED", 900, {**auto, "ai_routing": {"outcome": "LOCAL_KEPT"}}),  # has a verdict, waits for the user
            _row(7, "STAGED", 200000, auto),   # older than a day: not a recent failure
        ])
        s.commit()
        assert m._count_stuck_receipts(s) == 2


def test_stuck_count_is_cached_and_never_raises(monkeypatch):
    calls = []
    monkeypatch.setattr(m, "_refresh_stuck_receipts", lambda: calls.append(1))
    monkeypatch.setattr(m, "_STUCK_CACHE", {"value": 3, "at": None, "running": False})
    assert m._stuck_receipt_count() == 3  # returns the cached value at once
    import time
    for _ in range(50):
        if calls:
            break
        time.sleep(0.05)
    assert calls  # and kicked a background refresh


def test_refresh_failure_leaves_unknown(monkeypatch):
    import capitalguard.infrastructure.db.uow as uow
    monkeypatch.setattr(uow, "session_scope", lambda: (_ for _ in ()).throw(RuntimeError("db down")))
    monkeypatch.setattr(m, "_STUCK_CACHE", {"value": 5, "at": None, "running": True})
    m._refresh_stuck_receipts()
    assert m._STUCK_CACHE["value"] is None and m._STUCK_CACHE["running"] is False


def test_left_receipts_counted_for_seven_days():
    e = create_engine("sqlite://")
    R.__table__.create(e)
    auto = {"intake_mode": "DIRECT_AUTO"}
    with Session(e) as s:
        s.add_all([
            _row(1, "STAGED", 90000, {**auto, "ai_retry": {"notified": "LEFT"}}),
            _row(2, "STAGED", 90000, {**auto, "ai_retry": {"notified": "OK"}}),
            _row(3, "STAGED", 90000 * 9, {**auto, "ai_retry": {"notified": "LEFT"}}),  # older than 7 days
        ])
        s.commit()
        assert m._count_left_receipts(s) == 1
