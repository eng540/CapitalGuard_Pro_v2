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


def test_first_wait_is_short_then_twelve_hours(monkeypatch):
    monkeypatch.setattr(bs.settings, "TELEGRAM_BOT_TOKEN", "t", raising=False)
    monkeypatch.setattr(bs.settings, "TELEGRAM_ADMIN_CHAT_ID", "1", raising=False)
    sleeps, cycles = [], []

    async def fake_sleep(sec):
        sleeps.append(sec)
        if len(sleeps) == 3:
            raise asyncio.CancelledError

    async def fake_cycle(token, admin_id):
        cycles.append(1)

    monkeypatch.setattr(bs.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(bs, "run_backup_cycle", fake_cycle)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(bs.auto_backup_loop())
    assert sleeps == [30 * 60, 12 * 3600, 12 * 3600] and len(cycles) == 2


def test_notice_failure_never_raises(monkeypatch):
    class Boom:
        def __init__(self, *a, **k): pass
        async def __aenter__(self): raise bs.httpx.ConnectError("x")
        async def __aexit__(self, *a): return False

    monkeypatch.setattr(bs.httpx, "AsyncClient", Boom)
    asyncio.run(bs._notify_admin("t", "1", "x"))
