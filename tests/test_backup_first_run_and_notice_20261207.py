"""F-73: the first scheduled backup is not 12 h after every restart, and an undelivered or failed backup tells the admin."""
import asyncio

import pytest

from capitalguard.infrastructure.db import backup_service as bs


@pytest.fixture
def rec(monkeypatch):
    calls = {"notice": [], "sleep": []}

    async def fake_notify(token, admin_id, text):
        calls["notice"].append(text)

    monkeypatch.setattr(bs, "_notify_admin", fake_notify)
    return calls


def _patch(monkeypatch, *, create=None, send=True):
    async def fake_create():
        if create:
            raise create
        return "/tmp/x.sql"

    async def fake_send(**kw):
        return send

    monkeypatch.setattr(bs.BackupService, "create_backup", staticmethod(fake_create))
    monkeypatch.setattr(bs.BackupService, "send_backup_to_telegram", staticmethod(fake_send))


def test_delivered_backup_sends_no_notice(monkeypatch, rec):
    _patch(monkeypatch)
    asyncio.run(bs.run_backup_cycle("t", "1"))
    assert rec["notice"] == []


def test_created_but_not_sent_notifies_admin(monkeypatch, rec):
    _patch(monkeypatch, send=False)
    asyncio.run(bs.run_backup_cycle("t", "1"))
    assert len(rec["notice"]) == 1 and "لم تُرسل" in rec["notice"][0]


def test_failed_backup_notifies_admin_and_does_not_raise(monkeypatch, rec):
    _patch(monkeypatch, create=bs.BackupError("pg_dump failed", 1))
    asyncio.run(bs.run_backup_cycle("t", "1"))
    assert len(rec["notice"]) == 1 and "فشلت" in rec["notice"][0]


def test_restarts_do_not_rearm_the_first_delay(monkeypatch, tmp_path):
    from sqlalchemy import create_engine, insert
    from sqlalchemy.orm import sessionmaker
    from capitalguard.infrastructure.db.models import base
    from capitalguard.infrastructure.db.models.backup_schedule import BackupSchedule

    db = create_engine(f"sqlite:///{tmp_path / 'schedule.db'}")
    BackupSchedule.__table__.create(db)
    with db.begin() as conn:
        conn.execute(insert(BackupSchedule).values(id=1, due_epoch=0))
    monkeypatch.setattr(base, "SessionLocal", sessionmaker(db))
    start = 1700000000
    due = start + 30 * 60
    assert bs._next_backup(start) == (due, None, None)
    assert bs._next_backup(start + 123) == (due, None, None)
    lease_until, token, _ = bs._next_backup(due)
    assert token and lease_until == due + 30 * 60
    assert bs._next_backup(due) == (lease_until, None, None)
    assert bs._next_backup(due + 133) == (lease_until, None, None)
    delivered = due + 135
    assert bs._finish_backup(token, delivered, None) == delivered + 12 * 3600
    assert bs._next_backup(delivered + 1) == (delivered + 12 * 3600, None, None)


@pytest.mark.parametrize("fail_second", [False, True])
def test_multipart_backup_manifest_proves_exact_reassembly(tmp_path, monkeypatch, fail_second):
    import hashlib
    archive = tmp_path / "backup_pg_test.sql.gz"
    data = b"0123456789abcdefghijk"
    archive.write_bytes(data)
    monkeypatch.setattr(bs, "MAX_TELEGRAM_SIZE", 8)
    sent = []

    class Client:
        async def __aenter__(self): return self
        async def __aexit__(self, *args): return False
        async def post(self, url, *, data, files):
            from types import SimpleNamespace
            assert data["chat_id"] == "1"
            name, payload, _ = files["document"]
            sent.append((name, payload))
            return SimpleNamespace(status_code=503 if fail_second and len(sent) == 2 else 200,
                                   json=lambda: {"ok": True, "result": {"message_id": len(sent)}})

    monkeypatch.setattr(bs.httpx, "AsyncClient", lambda **_: Client())
    ok = asyncio.run(bs.BackupService.send_backup_to_telegram(str(archive), "test", "1"))
    assert ok is not fail_second
    if fail_second:
        assert len(sent) == 2 and all(".complete" not in name for name, _ in sent)
    else:
        assert len(sent) == 4
        assert b"".join(blob for _, blob in sent[:3]) == data
        assert all(len(blob) <= 8 for _, blob in sent[:3])
        assert sent[-1][0].endswith(".complete.txt")
        assert hashlib.sha256(data).hexdigest().encode() in sent[-1][1]


def test_notice_failure_never_raises(monkeypatch):
    class Boom:
        def __init__(self, *a, **k): pass
        async def __aenter__(self): raise bs.httpx.ConnectError("x")
        async def __aexit__(self, *a): return False

    monkeypatch.setattr(bs.httpx, "AsyncClient", Boom)
    asyncio.run(bs._notify_admin("t", "1", "x"))


def test_cycle_lines_use_the_railway_visible_logger(monkeypatch, caplog):
    """The delivery-observability fix: cycle lines must land on uvicorn.error.capitalguard.backup."""
    import logging

    async def fake_create():
        return "/tmp/x.sql"

    async def fake_send(**kw):
        return True

    monkeypatch.setattr(bs.BackupService, "create_backup", staticmethod(fake_create))
    monkeypatch.setattr(bs.BackupService, "send_backup_to_telegram", staticmethod(fake_send))
    with caplog.at_level(logging.INFO, logger="uvicorn.error.capitalguard.backup"):
        asyncio.run(bs.run_backup_cycle("t", "1"))
    assert any("Starting scheduled backup" in r.getMessage() for r in caplog.records)


def test_sent_line_uses_the_visible_logger(monkeypatch, caplog, tmp_path):
    import logging
    from types import SimpleNamespace

    f = tmp_path / "backup_pg_x.sql.gz"
    f.write_bytes(b"\x1f\x8b" + b"0" * 100)

    class Resp:
        status_code = 200
        def json(self): return {"ok": True, "result": {"message_id": 902}}

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, data=None, files=None, content=None):
            return Resp()

    monkeypatch.setattr(bs.httpx, "AsyncClient", lambda timeout=0: Client())
    async def fake_read(path):
        return b"0" * 100

    monkeypatch.setattr(bs, "_read_file_bytes", fake_read)
    with caplog.at_level(logging.INFO, logger="uvicorn.error.capitalguard.backup"):
        sent = asyncio.run(bs.BackupService.send_backup_to_telegram(
            backup_path=str(f), token="t", admin_id="7788990011", caption="c"))
    assert sent is True
    sent_lines = [r.getMessage() for r in caplog.records if "Backup sent" in r.getMessage()]
    assert len(sent_lines) == 1
    # The visible line carries no admin-identifying field; the delivery destination is unchanged.
    assert "7788990011" not in sent_lines[0] and "chat_id" not in sent_lines[0]
