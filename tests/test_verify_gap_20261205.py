"""/verify_gap is read-only, admin-only, windowed and capped; it prints counts and receipt IDs only."""
from datetime import datetime, timedelta, timezone
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from capitalguard.infrastructure.db.models.base import Base
from capitalguard.infrastructure.db.models.historical_signal import HistoricalImportBatch
from capitalguard.infrastructure.db.models.historical_forwarding import HistoricalForwardReceipt
from capitalguard.application.services.historical_inspect_service import verify_gap


def _session():
    e = create_engine("sqlite://")
    Base.metadata.create_all(e)
    return sessionmaker(bind=e)()


def _receipt(s, rid, raw_text, md, created=None):
    b = s.query(HistoricalImportBatch).first()
    if b is None:
        b = HistoricalImportBatch(batch_ref="b1", source_kind="FORWARD", manifest_hash="h")
        s.add(b)
        s.flush()
    r = HistoricalForwardReceipt(
        batch_id=b.id, receiver_chat_id=1, receiver_message_id=rid,
        source_origin_type="CHANNEL", content_hash=f"h{rid}",
        raw_text=raw_text, metadata_json=md,
        created_at=created or datetime.now(timezone.utc),
    )
    s.add(r)
    s.flush()
    return r.id


def _plan(asset="ETHUSDT", entry=100, entry_high=None, sl=90, pcts=(100,)):
    return {
        "asset": asset, "side": "LONG", "entry": entry, "entry_high": entry_high, "stop_loss": sl,
        "targets": [{"price": 110 + 10 * i, "close_percent": p} for i, p in enumerate(pcts)],
    }


def _lines(out):
    return {l.split(" ", 1)[0]: l for l in out.splitlines()}


def test_counts_each_check_from_stored_records():
    s = _session()
    _receipt(s, 1, "entry 100 stop 90 tp 110", {"ai_routing": {"outcome": "NON_SIGNAL", "final_reading": {}}})  # 2
    _receipt(s, 2, "long plan 100 90 110", {"ai_routing": {"outcome": "AI_PARSED", "final_reading": _plan(asset="BTCUSDT")}})  # 4
    _receipt(s, 3, "ETHUSDT LONG\nEntry: CMP", {"ai_routing": {"outcome": "AI_PARSED", "final_reading": _plan()}})  # 5
    md4 = {"ai_routing": {"outcome": "AI_PARSED", "final_reading": _plan(),
                          "contract": {"fields": {"leverage": {"value": "300", "status": "EXTRACTED"}}}},
           "decision_reading": {"leverage": 300}}
    _receipt(s, 4, "eth long 100 90 110 leverage 300x", md4)  # 8a
    md5 = {"ai_routing": {"outcome": "AI_PARSED", "final_reading": _plan(),
                          "contract": {"fields": {"leverage": {"value": "50", "status": "INFERRED"}}}},
           "decision_reading": {"leverage": 50}}
    _receipt(s, 5, "eth long 100 90 110 leverage 50x", md5)  # 8b
    _receipt(s, 6, "eth long 100 100 90 110", {"ai_routing": {"outcome": "AI_PARSED", "final_reading": _plan(entry_high=100)}})  # 10
    _receipt(s, 7, "eth long 100 90 110", {"ai_routing": {"outcome": "AI_PARSED", "final_reading": _plan(), "contract": {"fields": {"targets": [{"close_percent": {"value": "30", "status": "INFERRED"}}]}}}})  # 11
    _receipt(s, 8, "eth long 100 90 110 120", {"ai_routing": {"outcome": "AI_PARSED", "final_reading": _plan(pcts=(40, 40))}})  # 12a
    _receipt(s, 9, "eth long 100 90 110 120", {"ai_routing": {"outcome": "AI_PARSED", "final_reading": _plan(pcts=(50, None))}})  # 12b
    _receipt(s, 10, "eth long 100 90 110", {})  # no record
    s.commit()
    out = verify_gap(s, days=7, limit=200)
    L = _lines(out)
    assert L["2"].split(":")[1].strip().startswith("1")
    for code in ("4", "5", "8a", "8b", "10", "11", "12a", "12b"):
        assert L[code].split(":")[1].strip().startswith("1"), L[code]
    assert "بلا سجل ai_routing: 1" in out


def test_window_and_limit_are_enforced():
    s = _session()
    old = datetime.now(timezone.utc) - timedelta(days=40)
    _receipt(s, 1, "entry 100 stop 90 tp 110", {"ai_routing": {"outcome": "NON_SIGNAL", "final_reading": {}}}, created=old)
    for i in range(2, 6):
        _receipt(s, i, "entry 100 stop 90 tp 110", {"ai_routing": {"outcome": "NON_SIGNAL", "final_reading": {}}})
    s.commit()
    out = verify_gap(s, days=7, limit=3)
    assert "فُحص 3 |" in out and ": 3 |" in _lines(out)["2"]


def test_no_writes_and_no_text_leak(monkeypatch):
    s = _session()
    _receipt(s, 1, "eth long ZZSECRETZZ 100 90 110", {"ai_routing": {"outcome": "AI_PARSED", "final_reading": _plan()}})
    s.commit()
    def _boom(*a, **k):
        raise AssertionError("write attempted")
    real_flush = s.flush
    def _guard(*a, **k):
        assert not s.new and not s.dirty and not s.deleted, "pending writes"
        return real_flush(*a, **k)
    monkeypatch.setattr(s, "flush", _guard)
    monkeypatch.setattr(s, "commit", _boom)
    out = verify_gap(s, days=7, limit=200)
    assert "ZZSECRETZZ" not in out and "eth long" not in out
    monkeypatch.undo()
    assert s.query(HistoricalForwardReceipt).count() == 1


def test_command_registered_admin_only():
    import inspect
    from capitalguard.interfaces.telegram import admin_commands as a
    src = inspect.getsource(a)
    assert 'CommandHandler("verify_gap", verify_gap_cmd, filters=admin_filter)' in src
