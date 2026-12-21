"""/verify_gap is read-only, admin-only, windowed and capped; it prints counts and receipt IDs only."""
import asyncio
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from sqlalchemy import create_engine, event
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


def test_no_writes_guarded_by_sql_listener():
    """A before_cursor_execute guard rejects anything that is not a SELECT, at any stage of the call."""
    s = _session()
    _receipt(s, 1, "eth long 100 90 110", {"ai_routing": {"outcome": "AI_PARSED", "final_reading": _plan()}})
    s.commit()
    seen = []

    def _guard(conn, cursor, statement, parameters, context, executemany):
        seen.append(statement.strip().upper())
        if not statement.strip().upper().startswith("SELECT"):
            raise AssertionError("non-SELECT attempted: " + statement[:60])

    conn = s.connection()
    event.listen(conn, "before_cursor_execute", _guard)
    try:
        out = verify_gap(s, days=7, limit=200)
        assert s.query(HistoricalForwardReceipt).count() == 1  # a trailing read: still only SELECTs
    finally:
        event.remove(conn, "before_cursor_execute", _guard)
    assert seen and all(st.startswith("SELECT") for st in seen)
    assert "فُحص 1 |" in out


def test_no_text_leak_three_receipts():
    s = _session()
    _receipt(s, 1, "ZZALPHA raw text 100 90 110", {"ai_routing": {"outcome": "AI_PARSED", "final_reading": _plan(asset="ZZBETAUSDT")}})
    _receipt(s, 2, "eth long 100 90 110", {"ai_routing": {"outcome": "AI_PARSED", "final_reading": _plan()}, "decision_reading": {"note": "ZZGAMMA"}, "other_field": "ZZDELTA"})
    _receipt(s, 3, "entry 100 stop 90 tp 110 ZZEPSILON", {"ai_routing": {"outcome": "NON_SIGNAL", "final_reading": {}}})
    s.commit()
    out = verify_gap(s, days=7, limit=200)
    for tok in ("ZZALPHA", "ZZBETA", "ZZGAMMA", "ZZDELTA", "ZZEPSILON"):
        assert tok not in out, tok
    assert "إيصالات:" in out  # receipt IDs are the allowed identifier


class _Msg:
    def __init__(self):
        self.sent = []

    async def reply_text(self, text, **kw):
        await asyncio.sleep(0)
        self.sent.append(text)


def _upd(chat_id, args=None):
    m = _Msg()
    u = SimpleNamespace(effective_chat=SimpleNamespace(id=chat_id), message=m)
    return u, SimpleNamespace(args=args or []), m


def _fake_session_scope():
    @contextmanager
    def _cm():
        yield None
    return _cm


def test_handler_non_admin_gets_no_output(monkeypatch):
    from capitalguard.interfaces.telegram import admin_commands
    monkeypatch.setattr(admin_commands, "_is_admin", lambda cid: False)
    u, c, m = _upd(1, args=["7", "200"])
    asyncio.run(admin_commands.verify_gap_cmd(u, c))
    assert m.sent == []


def test_handler_error_path_reports_arabic_without_type_or_detail(monkeypatch):
    from capitalguard.interfaces.telegram import admin_commands
    import capitalguard.application.services.historical_inspect_service as svc
    import capitalguard.infrastructure.db.uow as uow
    monkeypatch.setattr(admin_commands, "_is_admin", lambda cid: True)
    monkeypatch.setattr(uow, "session_scope", _fake_session_scope())

    def _boom(s, days=7, limit=200):
        raise ValueError("secret detail")

    monkeypatch.setattr(svc, "verify_gap", _boom)
    u, c, m = _upd(1)
    asyncio.run(admin_commands.verify_gap_cmd(u, c))
    assert m.sent == ["تعذّرت قراءة فجوات التحقق (خطأ داخلي)؛ لم يتغير أي سجل، أعد المحاولة لاحقًا."]
    assert "secret detail" not in m.sent[0] and "ValueError" not in m.sent[0]


def test_handler_non_numeric_args_fall_back_to_defaults(monkeypatch):
    from capitalguard.interfaces.telegram import admin_commands
    import capitalguard.application.services.historical_inspect_service as svc
    import capitalguard.infrastructure.db.uow as uow
    monkeypatch.setattr(admin_commands, "_is_admin", lambda cid: True)
    monkeypatch.setattr(uow, "session_scope", _fake_session_scope())
    captured = {}

    def _fake(s, days=0, limit=0):
        captured.update(days=days, limit=limit)
        return "OK"

    monkeypatch.setattr(svc, "verify_gap", _fake)
    u, c, m = _upd(1, args=["abc", "xyz"])
    asyncio.run(admin_commands.verify_gap_cmd(u, c))
    assert captured == {"days": 7, "limit": 200} and m.sent == ["OK"]


def test_command_registered_admin_only():
    import inspect
    from capitalguard.interfaces.telegram import admin_commands as a
    src = inspect.getsource(a)
    assert 'CommandHandler("verify_gap", verify_gap_cmd, filters=admin_filter)' in src
