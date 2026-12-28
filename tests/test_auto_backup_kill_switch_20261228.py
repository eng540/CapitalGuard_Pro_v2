import asyncio

from capitalguard.infrastructure.db import backup_service


def test_kill_switch_off_by_default(monkeypatch):
    monkeypatch.delenv("CG_AUTO_BACKUP_DISABLED", raising=False)
    assert backup_service.auto_backup_disabled() is False


def test_kill_switch_stops_loop(monkeypatch):
    monkeypatch.setenv("CG_AUTO_BACKUP_DISABLED", "1")
    assert backup_service.auto_backup_disabled() is True
    # Returns immediately instead of entering the schedule loop.
    asyncio.run(asyncio.wait_for(backup_service.auto_backup_loop(), timeout=2))
