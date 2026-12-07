"""B14 (F-47): restore accepts only a plain pg_dump script. The guard runs at upload
(admin_commands.handle_restore_document) and again inside BackupService.restore_backup
before psql is ever invoked."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import capitalguard.infrastructure.db.backup_service as bs
import capitalguard.interfaces.telegram.admin_commands as ac

PG_DUMP_HEAD = b"--\n-- PostgreSQL database dump\n--\n\nSET statement_timeout = 0;\n"


def _write(tmp_path, content: bytes) -> str:
    p = tmp_path / "restore_test.sql"
    p.write_bytes(content)
    return str(p)


def test_is_pg_dump_accepts_real_dump(tmp_path):
    assert bs.is_pg_dump(_write(tmp_path, PG_DUMP_HEAD)) is True


def test_is_pg_dump_rejects_other_sql(tmp_path):
    assert bs.is_pg_dump(_write(tmp_path, b"DROP TABLE users;\n")) is False
    assert bs.is_pg_dump(_write(tmp_path, b"")) is False
    assert bs.is_pg_dump(str(tmp_path / "missing.sql")) is False


def test_restore_backup_refuses_non_dump_before_psql(tmp_path, monkeypatch):
    path = _write(tmp_path, b"DROP TABLE users;\n")
    called = []

    async def fake_exec(*a, **k):
        called.append(a)
        raise AssertionError("psql must never run for a non-dump file")

    # A valid DATABASE_URL makes the guard the only thing that can raise, so the probe
    # cannot pass via the unrelated missing-URL failure.
    monkeypatch.setattr(bs.settings, "DATABASE_URL", "postgresql://u:p@db.example:5432/app", raising=False)
    monkeypatch.setattr(bs.asyncio, "create_subprocess_exec", fake_exec)
    with pytest.raises(bs.BackupError) as ei:
        asyncio.run(bs.BackupService.restore_backup(path))
    assert "pg_dump" in str(ei.value)
    assert not called


def _doc_update(file_name="dump.sql"):
    return SimpleNamespace(
        effective_chat=SimpleNamespace(id=555000, type="private"),
        effective_user=SimpleNamespace(id=555000),
        message=SimpleNamespace(
            document=SimpleNamespace(file_name=file_name, file_id="fid"),
            reply_text=AsyncMock(),
        ),
    )


def test_handle_restore_document_rejects_non_dump(tmp_path, monkeypatch):
    monkeypatch.setattr(ac.settings, "TELEGRAM_ADMIN_CHAT_ID", "555000", raising=False)
    monkeypatch.chdir(tmp_path)

    bad = tmp_path / "upload.sql"
    bad.write_bytes(b"not a dump at all")

    async def fake_get_file(_fid):
        return SimpleNamespace(download_to_drive=AsyncMock(side_effect=lambda p: bad.replace(p)))

    update = _doc_update()
    context = SimpleNamespace(bot=SimpleNamespace(get_file=fake_get_file), user_data={})
    asyncio.run(ac.handle_restore_document(update, context))
    assert "pending_restore_path" not in context.user_data
    texts = [c.args[0] for c in update.message.reply_text.await_args_list]
    assert any("pg_dump" in t for t in texts)


def test_handle_restore_document_accepts_dump(tmp_path, monkeypatch):
    monkeypatch.setattr(ac.settings, "TELEGRAM_ADMIN_CHAT_ID", "555000", raising=False)
    monkeypatch.chdir(tmp_path)

    good = tmp_path / "upload.sql"
    good.write_bytes(PG_DUMP_HEAD)

    async def fake_get_file(_fid):
        return SimpleNamespace(download_to_drive=AsyncMock(side_effect=lambda p: good.replace(p)))

    update = _doc_update()
    context = SimpleNamespace(bot=SimpleNamespace(get_file=fake_get_file), user_data={})
    asyncio.run(ac.handle_restore_document(update, context))
    assert context.user_data.get("pending_restore_path", "").startswith("backups/restore_")
