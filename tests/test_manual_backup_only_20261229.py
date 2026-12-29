"""Owner order 2026-12-29: scheduled backups stopped completely.

Backups are manual only, when explicitly requested. No startup task,
no loop, no retry schedule, and no environment variable can re-arm one.
"""
import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from capitalguard.infrastructure.db import backup_service
from capitalguard.interfaces.telegram import admin_commands

SRC = Path(__file__).resolve().parents[1] / "src" / "capitalguard"


def test_no_scheduled_backup_machinery_exists():
    assert not hasattr(backup_service, "auto_backup_loop")
    assert not hasattr(backup_service, "_next_backup")
    assert not hasattr(backup_service, "_finish_backup")
    assert not hasattr(backup_service, "auto_backup_disabled")


def test_startup_creates_no_backup_task_regardless_of_env(monkeypatch):
    main_src = (SRC / "interfaces/api/main.py").read_text()
    assert "auto_backup" not in main_src
    assert "auto-backup" not in main_src
    # The old kill-switch variable is inert: nothing reads it.
    backup_src = (SRC / "infrastructure/db/backup_service.py").read_text()
    assert "CG_AUTO_BACKUP_DISABLED" not in backup_src
    for value in (None, "0", "1"):
        if value is None:
            monkeypatch.delenv("CG_AUTO_BACKUP_DISABLED", raising=False)
        else:
            monkeypatch.setenv("CG_AUTO_BACKUP_DISABLED", value)
        assert "auto_backup" not in main_src


def test_manual_backup_command_still_works(monkeypatch):
    replies = []

    async def reply_text(text, **kw):
        replies.append(text)

    update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=1),
        message=SimpleNamespace(reply_text=reply_text),
    )
    monkeypatch.setattr(admin_commands, "_is_admin", lambda chat_id: True)
    create = AsyncMock(return_value="/tmp/manual.sql.gz")
    send = AsyncMock(return_value="SENT")
    monkeypatch.setattr(
        admin_commands.BackupService, "create_backup", create)
    monkeypatch.setattr(
        admin_commands.BackupService, "send_backup_to_telegram", send)
    asyncio.run(admin_commands.cmd_backup(update, None))
    create.assert_awaited_once()
    send.assert_awaited_once()
    assert any("جارٍ إنشاء النسخة" in r for r in replies)
