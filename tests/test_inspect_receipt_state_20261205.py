"""/inspect_receipt r:<id> prints ops state only (numbers, keys, 8-char hash prefix, never text), SELECT only;
ops_counters also reports the receipt-retry env flag alongside the two existing non-secret flags."""
from contextlib import contextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from capitalguard.infrastructure.db.models.base import Base
from capitalguard.infrastructure.db.models.historical_signal import HistoricalImportBatch
from capitalguard.infrastructure.db.models.historical_forwarding import HistoricalForwardReceipt
from capitalguard.application.services.historical_inspect_service import inspect_receipt_state, ops_counters


def _session():
    e = create_engine("sqlite://")
    Base.metadata.create_all(e)
    return sessionmaker(bind=e)()


def _receipt(s, rid, raw_text="eth long 100 90 110", md=None, status="INGESTED", evidence_id=None, batch_md=None):
    b = s.query(HistoricalImportBatch).first()
    if b is None:
        b = HistoricalImportBatch(batch_ref="b1", source_kind="FORWARD", manifest_hash="h", status="EVIDENCE_INGESTED",
                                  metadata_json=batch_md)
        s.add(b)
        s.flush()
    r = HistoricalForwardReceipt(
        id=rid, batch_id=b.id, receiver_chat_id=1, receiver_message_id=rid * 10,
        source_origin_type="CHANNEL", content_hash="abcdef1234567890",
        source_chat_id=-1001, source_message_id=rid * 100,
        raw_text=raw_text, metadata_json=md or {},
        validation_status=status, evidence_id=evidence_id,
        created_at=datetime.now(timezone.utc),
    )
    s.add(r)
    s.flush()
    return r.id


def test_state_fields_printed():
    s = _session()
    _receipt(s, 5, md={"intake_mode": "DIRECT_AUTO", "note": "ZZSECRET"}, evidence_id=77,
             batch_md={"owner_review": {"approved": True}}, raw_text="ZZRAW text 100 90")
    s.commit()
    out = inspect_receipt_state(s, 5)
    assert "إيصال 5 |" in out and "حالة INGESTED" in out
    assert "حالة الدفعة EVIDENCE_INGESTED" in out and "اعتماد المالك نعم" in out
    assert "intake_mode: DIRECT_AUTO" in out and "evidence_id: 77" in out
    assert "مصدر -1001/500" in out and "هاش: abcdef12" in out
    assert "abcdef1234567890" not in out  # 8-char prefix only
    for tok in ("ZZSECRET", "ZZRAW"):
        assert tok not in out, tok


def test_state_unknown_id_and_empty_fields():
    s = _session()
    _receipt(s, 6)
    s.commit()
    assert "لا إيصال" in inspect_receipt_state(s, 999)
    out = inspect_receipt_state(s, 6)
    assert "intake_mode: -" in out and "evidence_id: -" in out and "اعتماد المالك -" in out


def test_state_is_select_only_guarded():
    s = _session()
    _receipt(s, 7)
    s.commit()
    seen = []

    def _guard(conn, cursor, statement, parameters, context, executemany):
        seen.append(statement.strip().upper())
        if not statement.strip().upper().startswith("SELECT"):
            raise AssertionError("non-SELECT attempted: " + statement[:60])

    conn = s.connection()
    event.listen(conn, "before_cursor_execute", _guard)
    try:
        out = inspect_receipt_state(s, 7)
        assert "إيصال 7 |" in out
    finally:
        event.remove(conn, "before_cursor_execute", _guard)
    assert seen and all(st.startswith("SELECT") for st in seen)


def test_ops_counters_reports_retry_flag():
    s = _session()
    out = ops_counters(s)
    assert "HISTORICAL_AI_RECEIPT_RETRY_ENABLED=" in out
    assert "HISTORICAL_AI_ROUTING_MODE=" in out and "SINGLE_TRUTH_READER_ENABLED=" in out


def test_command_dispatches_receipt_id_form(monkeypatch):
    import asyncio
    from capitalguard.interfaces.telegram import admin_commands as a
    import capitalguard.application.services.historical_inspect_service as svc
    import capitalguard.infrastructure.db.uow as uow

    sent = []

    class _Msg:
        async def reply_text(self, text, **kw):
            sent.append(text)

    @contextmanager
    def _cm():
        yield None

    calls = []
    monkeypatch.setattr(a, "_is_admin", lambda cid: True)
    monkeypatch.setattr(uow, "session_scope", _cm)
    monkeypatch.setattr(svc, "inspect_receipt_state", lambda s, rid: calls.append(rid) or "state-ok")
    upd = SimpleNamespace(effective_chat=SimpleNamespace(id=1), message=_Msg())
    asyncio.run(a.inspect_receipt_cmd(upd, SimpleNamespace(args=["r:42"])))
    asyncio.run(a.inspect_receipt_cmd(upd, SimpleNamespace(args=["r:x"])))
    assert calls == [42]                       # r:42 dispatched to the state view
    assert sent[0] == "state-ok"
    assert sent[1].startswith("الاستخدام:")    # malformed r: form falls back to usage
