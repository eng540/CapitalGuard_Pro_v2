"""Backup and admin-command secret hygiene.

The DB password must never reach argv, logs, exception text or Telegram replies.
Negative controls: each test proves the secret WAS in the input.
"""
import asyncio
import logging
import os
import stat
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from capitalguard.infrastructure.db import backup_service as bs
from capitalguard.interfaces.telegram import admin_commands as ac

SECRET = "S3cr:et@pw%40/x"  # contains ':' '@' '%' '/' on purpose
ENC = "S3cr%3Aet%40pw%2540%2Fx"
URL = f"postgresql://cguser:{ENC}@db.example.internal:6543/cgdb?sslmode=require"
HOST_MARK = "db.example.internal"


class _Proc:
    def __init__(self, rc, calls, captured):
        self.returncode = rc
        self._captured = captured

    async def communicate(self):
        return b"", b""


def _patch_exec(monkeypatch, rc=0):
    captured = {}

    async def fake_exec(*args, **kwargs):
        captured["argv"] = list(args)
        captured["env"] = kwargs.get("env")
        captured["stdout"] = kwargs.get("stdout")
        captured["stderr"] = kwargs.get("stderr")
        if "-f" in args:
            open(args[args.index("-f") + 1], "w").write("partial")
        pf = (kwargs.get("env") or {}).get("PGPASSFILE")
        if pf:
            captured["pf_exists"] = os.path.exists(pf)
            captured["pf_mode"] = stat.S_IMODE(os.stat(pf).st_mode)
            captured["pf_dir_mode"] = stat.S_IMODE(os.stat(os.path.dirname(pf)).st_mode)
            captured["pf_text"] = open(pf).read()
        return _Proc(rc, None, captured)

    monkeypatch.setattr(bs.asyncio, "create_subprocess_exec", fake_exec)
    return captured


@pytest.fixture
def setup(monkeypatch, tmp_path):
    monkeypatch.setattr(bs, "BACKUP_DIR", tmp_path / "b")
    monkeypatch.setattr(bs.settings, "DATABASE_URL", "postgresql+psycopg://" + URL.split("://", 1)[1], raising=False)
    monkeypatch.setenv("PGPASSWORD", "leftover-env-secret")
    monkeypatch.setenv("DATABASE_URL", URL)
    return tmp_path


def test_parse_url_roundtrip_and_control():
    info = bs._parse_pg_url(URL)
    assert info["password"] == SECRET  # control: the secret really is in the input
    assert (info["host"], info["port"], info["dbname"], info["user"]) == (HOST_MARK, "6543", "cgdb", "cguser")
    assert info["env:PGSSLMODE"] == "require"


def test_parse_url_rejects_without_echo():
    for bad in ("", "mysql://u:p@h/d", "postgresql://u:" + "TOPSECRETPW" + "@/db", "not a url"):
        with pytest.raises(bs.BackupError) as ei:
            bs._parse_pg_url(bad)
        assert str(ei.value) == "invalid database configuration"
        assert "TOPSECRETPW" not in str(ei.value)
        assert ei.value.__cause__ is None


def test_unknown_query_params_not_forwarded():
    info = bs._parse_pg_url("postgresql://u:p@h/d?options=-c%20x&sslmode=disable&host=evil")
    assert not any(k.startswith("env:") and k != "env:PGSSLMODE" for k in info)
    assert info["host"] == "h"


@pytest.mark.asyncio
async def test_create_backup_secret_not_in_argv_and_passfile_safe(setup, monkeypatch, caplog):
    cap = _patch_exec(monkeypatch)
    caplog.set_level(logging.DEBUG)
    out_file = None

    path = await bs.BackupService.create_backup()
    assert os.path.exists(path)
    argv = cap["argv"]
    assert argv[0] == "pg_dump"
    assert not any(SECRET in x or ENC in x or HOST_MARK in x or "cguser" in x or "postgresql" in x for x in argv)
    assert "-d" not in argv
    env = cap["env"]
    assert "PGPASSWORD" not in env and "DATABASE_URL" not in env
    assert env["PGHOST"] == HOST_MARK and env["PGUSER"] == "cguser" and env["PGSSLMODE"] == "require"
    assert cap["pf_exists"] and cap["pf_mode"] == 0o600 and cap["pf_dir_mode"] == 0o700
    # libpq passfile format: host:port:db:user:password with ':' and '\' escaped
    assert cap["pf_text"] == "*:*:*:*:" + SECRET.replace("\\", "\\\\").replace(":", "\\:") + "\n"
    assert not os.path.exists(env["PGPASSFILE"]) and not os.path.exists(os.path.dirname(env["PGPASSFILE"]))
    assert cap["stderr"] == asyncio.subprocess.DEVNULL and cap["stdout"] == asyncio.subprocess.DEVNULL
    text = caplog.text
    assert SECRET not in text and ENC not in text and HOST_MARK not in text


@pytest.mark.asyncio
async def test_create_backup_failure_fixed_text_no_leak_and_cleanup(setup, monkeypatch, caplog):
    cap = _patch_exec(monkeypatch, rc=1)
    caplog.set_level(logging.DEBUG)
    with pytest.raises(bs.BackupError) as ei:
        await bs.BackupService.create_backup()
    assert str(ei.value) == "pg_dump failed"
    assert SECRET not in caplog.text and HOST_MARK not in caplog.text and ENC not in caplog.text
    assert "code 1" in caplog.text
    pf = cap["env"]["PGPASSFILE"]
    assert not os.path.exists(os.path.dirname(pf))  # temp dir removed on failure too
    assert list((setup / "b").glob("*.sql")) == []


@pytest.mark.asyncio
async def test_passfile_removed_when_subprocess_launch_raises(setup, monkeypatch):
    seen = {}

    async def boom(*a, **k):
        seen["pf"] = k["env"]["PGPASSFILE"]
        raise FileNotFoundError("pg_dump")

    monkeypatch.setattr(bs.asyncio, "create_subprocess_exec", boom)
    with pytest.raises(FileNotFoundError):
        await bs.BackupService.create_backup()
    assert not os.path.exists(os.path.dirname(seen["pf"]))


@pytest.mark.asyncio
async def test_restore_secret_not_in_argv_and_error_fixed(setup, monkeypatch, caplog):
    cap = _patch_exec(monkeypatch, rc=2)
    caplog.set_level(logging.DEBUG)
    with pytest.raises(bs.BackupError) as ei:
        await bs.BackupService.restore_backup("/tmp/x.sql")
    assert str(ei.value) == "psql restore failed"
    argv = cap["argv"]
    assert argv[0] == "psql" and "-d" not in argv
    assert not any(SECRET in a or ENC in a or HOST_MARK in a or "postgresql" in a for a in argv)
    assert SECRET not in caplog.text and HOST_MARK not in caplog.text


@pytest.mark.asyncio
async def test_telegram_send_errors_type_only(monkeypatch, tmp_path, caplog):
    import httpx

    f = tmp_path / "b.sql"
    f.write_text("x")
    token = "123456:TOKEN-SECRET"

    class C:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, **k):
            raise httpx.ConnectError(f"failed for {url}")

    monkeypatch.setattr(bs.httpx, "AsyncClient", C)
    caplog.set_level(logging.DEBUG)
    ok = await bs.BackupService.send_backup_to_telegram(str(f), token, "1")
    assert ok is False
    assert token not in caplog.text and "ConnectError" in caplog.text


def _upd(chat_id=7):
    msg = SimpleNamespace(reply_text=AsyncMock())
    return SimpleNamespace(effective_chat=SimpleNamespace(id=chat_id), message=msg), msg


@pytest.mark.asyncio
async def test_cmd_backup_reply_and_log_do_not_echo_exception(monkeypatch, caplog):
    monkeypatch.setattr(ac.settings, "TELEGRAM_ADMIN_CHAT_ID", "7", raising=False)
    leak = f"postgresql://cguser:{SECRET}@{HOST_MARK}/cgdb"
    monkeypatch.setattr(ac.BackupService, "create_backup", AsyncMock(side_effect=Exception(leak)))
    upd, msg = _upd()
    caplog.set_level(logging.DEBUG)
    await ac.cmd_backup(upd, SimpleNamespace())
    sent = " ".join(str(c) for c in msg.reply_text.await_args_list)
    assert SECRET not in sent and HOST_MARK not in sent
    assert SECRET not in caplog.text and HOST_MARK not in caplog.text and "Traceback" not in caplog.text
    assert "cmd_backup failed (Exception)" in caplog.text
    assert len(msg.reply_text.await_args_list) == 2  # progress + fixed failure text
