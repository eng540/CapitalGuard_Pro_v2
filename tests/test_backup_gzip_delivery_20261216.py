"""F-84: the same dump is delivered through the existing Telegram path by gzip compression.

Live cause (Core 5054f692, 2026-12-16 03:31:48 Aden): the scheduled backup was created
(367.3 MB plain SQL) but skipped by the 45 MB send cap, and the fallback notice left no
verifiable trace. These tests pin: gzip round-trip of the exact generated format, the
restore path's transparent inflation, cleanup covering .sql.gz, and a logged non-200 notice.
"""
import asyncio
import gzip
import logging
from pathlib import Path

import pytest

from capitalguard.infrastructure.db import backup_service as bs

HEADER = (
    b"--\n-- PostgreSQL database dump\n--\n\n"
    b"-- Dumped from database version 18.1\n"
    b"-- Dumped by pg_dump version 18.1\n\n"
    b"SET statement_timeout = 0;\n"
)
BODY = b"CREATE TABLE t (id int);\nINSERT INTO t VALUES (1);\n" * 5000


def _write_pair(tmp_path: Path):
    plain = tmp_path / "backup_pg_20261216_003034.sql"
    plain.write_bytes(HEADER + BODY)
    gz = bs._gzip_backup(plain)
    return plain, gz


def test_gzip_roundtrip_keeps_generated_contract(tmp_path):
    plain, gz = _write_pair(tmp_path)
    assert gz.name == plain.name + ".gz"
    assert gz.stat().st_size < plain.stat().st_size
    assert bs.is_pg_dump(str(plain)) and bs.is_pg_dump(str(gz))
    assert bs._generated_dump_major(str(plain)) == bs._generated_dump_major(str(gz)) == 18


def test_is_pg_dump_rejects_garbage_gzip(tmp_path):
    bad = tmp_path / "backup_pg_x.sql.gz"
    bad.write_bytes(b"\x1f\x8b not really gzip")
    assert bs.is_pg_dump(str(bad)) is False


def test_cleanup_covers_compressed_backups(monkeypatch, tmp_path):
    monkeypatch.setattr(bs, "BACKUP_DIR", tmp_path)
    monkeypatch.setattr(bs, "MAX_BACKUPS", 1)
    import time
    old_gz = tmp_path / "backup_pg_20261215_000000.sql.gz"
    old_gz.write_bytes(b"\x1f\x8b")
    new_plain = tmp_path / "backup_pg_20261216_000000.sql"
    new_plain.write_bytes(b"x")
    now = time.time()
    import os
    os.utime(old_gz, (now - 100, now - 100))
    os.utime(new_plain, (now, now))
    bs._cleanup_old_backups()
    assert not old_gz.exists() and new_plain.exists()


def test_notify_admin_logs_rejected_notice(monkeypatch, caplog):
    class Resp:
        status_code = 403

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, data=None):
            return Resp()

    monkeypatch.setattr(bs.httpx, "AsyncClient", lambda timeout=0: Client())
    with caplog.at_level(logging.WARNING, logger=bs.logger.name):
        asyncio.run(bs._notify_admin("t", "1", "hello"))
    assert any("rejected: HTTP 403" in r.getMessage() for r in caplog.records)


def test_restore_inflates_gzip_and_cleans_tmp(monkeypatch, tmp_path):
    plain, gz = _write_pair(tmp_path)
    seen = {}

    monkeypatch.setattr(bs, "_get_pg_url", lambda: "postgresql://u@h/db")
    monkeypatch.setattr(bs, "_parse_pg_url", lambda url: {})

    class Env:
        def __enter__(self):
            return {}

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(bs, "_libpq_env", lambda url: Env())

    async def fake_major(env):
        return 18

    monkeypatch.setattr(bs, "_backup_server_major", fake_major)
    monkeypatch.setattr(bs, "_backup_client", lambda major, tool: f"/fake/{tool}")

    class Proc:
        returncode = 0

        async def communicate(self, input=None):
            return (b"", b"")

    async def fake_exec(*cmd, **kw):
        seen["cmd"] = cmd
        return Proc()

    monkeypatch.setattr(bs.asyncio, "create_subprocess_exec", fake_exec)
    asyncio.run(bs.BackupService.restore_backup(str(gz)))
    fed = seen["cmd"][-1]
    assert fed.endswith(".sql") and not fed.endswith(".gz")
    assert not Path(fed).exists()  # temp inflate removed


def test_restore_upload_suffix_acceptance():
    from capitalguard.interfaces.telegram.admin_commands import _restore_upload_suffix, _RESTORE_TMP_RE

    assert _restore_upload_suffix("backup_pg_20261216_003034.sql.gz") == ".sql.gz"
    assert _restore_upload_suffix("backup_pg_20261216_003034.sql") == ".sql"
    assert _restore_upload_suffix("dump.gz") is None
    assert _restore_upload_suffix("dump.sql.gz.exe") is None
    assert _restore_upload_suffix(None) is None
    assert _restore_upload_suffix(123) is None
    hexid = "a" * 32
    assert _RESTORE_TMP_RE.match(f"backups/restore_{hexid}.sql")
    assert _RESTORE_TMP_RE.match(f"backups/restore_{hexid}.sql.gz")
    assert not _RESTORE_TMP_RE.match(f"backups/restore_{hexid}.gz")
    assert not _RESTORE_TMP_RE.match(f"backups/restore_{hexid}.sql.gz.bak")
    assert not _RESTORE_TMP_RE.match("other/restore_" + hexid + ".sql")


def test_restore_upload_filter_matches_only_restore_dumps():
    from types import SimpleNamespace
    from capitalguard.interfaces.telegram.admin_commands import _RestoreDumpUploadFilter

    f = _RestoreDumpUploadFilter()
    assert f.filter(SimpleNamespace(document=SimpleNamespace(file_name="x.sql"))) is True
    assert f.filter(SimpleNamespace(document=SimpleNamespace(file_name="x.sql.gz"))) is True
    assert f.filter(SimpleNamespace(document=SimpleNamespace(file_name="x.gz"))) is False
    assert f.filter(SimpleNamespace(document=SimpleNamespace(file_name="x.pdf"))) is False
    assert f.filter(SimpleNamespace(document=None)) is False


def test_restore_rejects_decompressed_overflow_without_partial(monkeypatch, tmp_path):
    """The announced cap: overflow raises BEFORE psql, with no partial restore and no temp left."""
    import tempfile as _tf

    monkeypatch.setattr(bs, "MAX_RESTORE_DECOMPRESSED_BYTES", 1024)
    big = tmp_path / "backup_pg_big.sql"
    big.write_bytes(HEADER + BODY * 50)          # well over 1 KB
    gz = bs._gzip_backup(big)

    monkeypatch.setattr(bs, "_get_pg_url", lambda: "postgresql://u@h/db")
    monkeypatch.setattr(bs, "_parse_pg_url", lambda url: {})
    called = []

    async def fake_plain(path, major, connection):
        called.append(path)

    monkeypatch.setattr(bs.BackupService, "_restore_plain", staticmethod(fake_plain))
    before = set(Path(_tf.gettempdir()).glob("restore_inflate_*"))
    with pytest.raises(bs.BackupError, match="announced restore size cap"):
        asyncio.run(bs.BackupService.restore_backup(str(gz)))
    assert called == []                                # psql path never reached
    assert set(Path(_tf.gettempdir()).glob("restore_inflate_*")) == before   # no partial temp left


def test_valid_backup_passes_under_announced_cap(monkeypatch, tmp_path):
    monkeypatch.setattr(bs, "MAX_RESTORE_DECOMPRESSED_BYTES", 1024 * 1024)
    plain, gz = _write_pair(tmp_path)
    monkeypatch.setattr(bs, "_get_pg_url", lambda: "postgresql://u@h/db")
    monkeypatch.setattr(bs, "_parse_pg_url", lambda url: {})
    seen = {}

    async def fake_plain(path, major, connection):
        seen["path"] = path

    monkeypatch.setattr(bs.BackupService, "_restore_plain", staticmethod(fake_plain))
    asyncio.run(bs.BackupService.restore_backup(str(gz)))
    assert seen["path"].endswith(".sql") and not Path(seen["path"]).exists()
