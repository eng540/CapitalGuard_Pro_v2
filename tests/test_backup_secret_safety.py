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
GENERATED_HEADER = b"-- PostgreSQL database dump\n-- Dumped from database version 15.20\n-- Dumped by pg_dump version 15.20\n\nSET statement_timeout = 0;\n"


class _Proc:
    def __init__(self, rc, calls, captured):
        self.returncode = rc
        self._captured = captured

    async def communicate(self, input=None):
        self._captured["stdin"] = input
        return b"", b""


def _patch_exec(monkeypatch, rc=0):
    captured = {}

    async def fake_exec(*args, **kwargs):
        captured["argv"] = list(args)
        captured["env"] = kwargs.get("env")
        captured["stdout"] = kwargs.get("stdout")
        captured["stderr"] = kwargs.get("stderr")
        if args[0].endswith("pg_dump") and "-f" in args:
            with open(args[args.index("-f") + 1], "wb") as stream:
                stream.write(GENERATED_HEADER if rc == 0 else b"partial")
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
    monkeypatch.setattr(bs, "_backup_server_major", AsyncMock(return_value=15))
    monkeypatch.setattr(bs, "_backup_client", lambda major, tool: tool)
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
    assert env["PATH"] == os.environ["PATH"]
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
    cap = _patch_exec(monkeypatch, rc=3)
    caplog.set_level(logging.DEBUG)
    with pytest.raises(bs.BackupError) as ei:
        dump = setup / "x.sql"
        dump.write_bytes(GENERATED_HEADER)
        await bs.BackupService.restore_backup(str(dump))
    assert str(ei.value) == "psql restore failed"
    argv = cap["argv"]
    assert argv[0] == "psql" and "-d" not in argv
    assert "-X" in argv and "--single-transaction" in argv
    assert argv[-4:-1] == ["-f", "-", "-f"] and b"server_version_num" in cap["stdin"]
    assert "ON_ERROR_STOP=1" in argv and "ON_ERROR_STOP=0" not in argv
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

        async def aclose(self):
            await self.__aexit__()

        async def post(self, url, **k):
            raise httpx.ConnectError(f"failed for {url}")

    monkeypatch.setattr(bs.httpx, "AsyncClient", C)
    caplog.set_level(logging.DEBUG)
    ok = await bs.BackupService.send_backup_to_telegram(str(f), token, "1")
    assert ok == "NOT_SENT"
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


def test_child_env_is_minimal_and_explicit(monkeypatch):
    junk = {
        "PGHOSTADDR": "10.9.9.9", "PGOPTIONS": "-c x=y", "PGSERVICE": "svc", "PGSERVICEFILE": "/x",
        "PGSYSCONFDIR": "/y", "PGPASSWORD": "pw", "PGPASSFILE": "/z", "PGUSER": "evil", "PGHOST": "evil",
        "PGSSLMODE": "disable", "PGCONNECT_TIMEOUT": "99", "PGSSLCERT": "/c",
        "TELEGRAM_BOT_TOKEN": "123:TOK", "NVIDIA_API_KEY": "nv-key", "ALERT_DIAG_KEY": "dk", "DATABASE_URL": URL,
        "REDIS_URL": "redis://:rpw@h/0", "HOME": "/root", "LD_PRELOAD": "/evil.so",
    }
    for k, v in junk.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("LC_ALL", "C.UTF-8")
    monkeypatch.setenv("LANG", "C.UTF-8")
    with bs._libpq_env("postgresql://u:p@h:5432/d") as env:
        # nothing from the junk set survives except what libpq setup then writes itself
        assert env["PGHOST"] == "h" and env["PGUSER"] == "u" and env["PGDATABASE"] == "d"
        assert env["PGPORT"] == "5432"
        for k in ("PGHOSTADDR", "PGOPTIONS", "PGSERVICE", "PGSERVICEFILE", "PGSYSCONFDIR", "PGPASSWORD",
                  "PGSSLMODE", "PGCONNECT_TIMEOUT", "PGSSLCERT", "TELEGRAM_BOT_TOKEN", "NVIDIA_API_KEY",
                  "ALERT_DIAG_KEY", "DATABASE_URL", "REDIS_URL", "HOME", "LD_PRELOAD"):
            assert k not in env, k
        assert env["PATH"] == os.environ["PATH"] and env["LC_ALL"] == "C.UTF-8" and env["LANG"] == "C.UTF-8"
        allowed = {"PATH", "LANG", "LANGUAGE", "TZ", "TMPDIR", "PGHOST", "PGPORT", "PGDATABASE", "PGUSER", "PGPASSFILE"}
        assert all(k in allowed or k.startswith("LC_") for k in env), sorted(env)


def test_url_sslmode_still_forwarded_with_minimal_env(monkeypatch):
    monkeypatch.setenv("PGSSLMODE", "disable")
    with bs._libpq_env("postgresql://u:p@h/d?sslmode=verify-full&sslrootcert=/ca.pem&connect_timeout=7") as env:
        assert env["PGSSLMODE"] == "verify-full" and env["PGSSLROOTCERT"] == "/ca.pem"
        assert env["PGCONNECT_TIMEOUT"] == "7"


def test_safe_failure_label_arabic_cause_and_exit_code_only():
    # Arabic cause + exit code named in Arabic; never the class name or raw text.
    assert ac._safe_failure_label(bs.BackupError("pg_dump failed", 1)) == (
        "فشلت أداة إنشاء النسخة الاحتياطية (رمز خروج الأداة: 1)"
    )
    assert ac._safe_failure_label(bs.BackupError("invalid database configuration")) == (
        "إعدادات قاعدة البيانات غير صالحة"
    )
    leak = Exception(f"postgresql://cguser:{SECRET}@{HOST_MARK}/cgdb")
    assert ac._safe_failure_label(leak) == "خطأ داخلي غير متوقع"  # never the type or the message


@pytest.mark.asyncio
async def test_cmd_backup_reply_shows_arabic_cause_and_exit_code(monkeypatch):
    monkeypatch.setattr(ac.settings, "TELEGRAM_ADMIN_CHAT_ID", "7", raising=False)
    monkeypatch.setattr(ac.BackupService, "create_backup", AsyncMock(side_effect=bs.BackupError("pg_dump failed", 1)))
    upd, msg = _upd()
    await ac.cmd_backup(upd, SimpleNamespace())
    last = msg.reply_text.await_args_list[-1]
    assert "فشل إنشاء النسخة الاحتياطية: فشلت أداة إنشاء النسخة الاحتياطية (رمز خروج الأداة: 1)" in last.args[0]
    assert "BackupError" not in last.args[0] and "pg_dump failed" not in last.args[0]
    assert "server logs" not in last.args[0] and "سجلات" not in last.args[0]


@pytest.mark.asyncio
async def test_restore_download_failure_reply_and_log_do_not_echo(monkeypatch, caplog):
    monkeypatch.setattr(ac.settings, "TELEGRAM_ADMIN_CHAT_ID", "7", raising=False)
    leak = f"https://api.telegram.org/file/bot123:TOKEN-SECRET/{SECRET}"
    doc = SimpleNamespace(file_name="r.sql", file_id="f")
    msg = SimpleNamespace(reply_text=AsyncMock(), document=doc)
    upd = SimpleNamespace(effective_chat=SimpleNamespace(id=7, type="private"), effective_user=SimpleNamespace(id=7), message=msg)
    ctx = SimpleNamespace(bot=SimpleNamespace(get_file=AsyncMock(side_effect=Exception(leak))), user_data={})
    caplog.set_level(logging.DEBUG)
    await ac.handle_restore_document(upd, ctx)
    sent = " ".join(str(c) for c in msg.reply_text.await_args_list)
    assert "TOKEN-SECRET" not in sent and SECRET not in sent
    assert "TOKEN-SECRET" not in caplog.text and SECRET not in caplog.text and "Traceback" not in caplog.text
    assert "download failed (Exception)" in caplog.text
    assert msg.reply_text.await_args_list[-1].args[0] == "❌ فشل تنزيل الملف."
    assert "pending_restore_path" not in ctx.user_data


@pytest.mark.asyncio
async def test_unexpected_restore_error_uses_safe_unconfirmed_reply(monkeypatch, caplog):
    monkeypatch.setattr(ac.settings, "TELEGRAM_ADMIN_CHAT_ID", "7", raising=False)
    leak = f"postgresql://cguser:{SECRET}@{HOST_MARK}/cgdb"
    monkeypatch.setattr(ac.BackupService, "restore_backup", AsyncMock(side_effect=Exception(leak)))
    q = SimpleNamespace(
        answer=AsyncMock(), edit_message_text=AsyncMock(), data=ac._CB_CONFIRM_RESTORE,
        from_user=SimpleNamespace(id=7), message=SimpleNamespace(reply_text=AsyncMock()),
    )
    ctx = SimpleNamespace(user_data={"pending_restore_path": "/tmp/x.sql", "pending_restore_file": "x.sql"})
    caplog.set_level(logging.DEBUG)
    await ac.handle_restore_confirmation(SimpleNamespace(callback_query=q), ctx)
    sent = " ".join(str(c) for c in q.message.reply_text.await_args_list)
    assert SECRET not in sent and HOST_MARK not in sent and "تعذّر تأكيد نتيجة الاسترجاع" in sent
    assert SECRET not in caplog.text and "Traceback" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("exc_type, expected", [
    (ValueError, "⚠️ منح Alpha غير صالح؛ راجع المعرّف والمزايا. لم يُسجّل شيء."),
    (RuntimeError, "❌ تعذر تسجيل منح Alpha. لم يتم تحصيل أي مبلغ."),
])
async def test_grant_alpha_replies_never_echo_exception(monkeypatch, caplog, exc_type, expected):
    monkeypatch.setattr(ac.settings, "TELEGRAM_ADMIN_CHAT_ID", "7", raising=False)
    leak = f"postgresql://cguser:{SECRET}@{HOST_MARK}/cgdb"
    repo = SimpleNamespace(find_by_telegram_id=lambda tid: SimpleNamespace(id=1))
    monkeypatch.setattr(ac, "UserRepository", lambda s: repo)

    class Ent:
        def __init__(self, **k):
            pass

        def grant_alpha(self, *a, **k):
            raise exc_type(leak)

    monkeypatch.setattr(ac, "EntitlementService", Ent)
    msg = SimpleNamespace(reply_text=AsyncMock())
    upd = SimpleNamespace(effective_chat=SimpleNamespace(id=7), effective_user=SimpleNamespace(id=7), message=msg)
    ctx = SimpleNamespace(args=["5", "F1"])
    caplog.set_level(logging.DEBUG)
    fn = getattr(ac.grant_alpha_cmd, "__wrapped__", ac.grant_alpha_cmd)
    await fn(upd, ctx, object())
    sent = " ".join(str(c) for c in msg.reply_text.await_args_list)
    assert SECRET not in sent and HOST_MARK not in sent
    assert msg.reply_text.await_args_list[-1].args[0] == expected
    assert SECRET not in caplog.text and HOST_MARK not in caplog.text and "Traceback" not in caplog.text


@pytest.mark.asyncio
async def test_restore_error_replies_failure_only_and_cleans_staging(setup, monkeypatch):
    monkeypatch.chdir(setup)
    from pathlib import Path
    path = Path('backups/restore_0123456789abcdef0123456789abcdef.sql')
    path.parent.mkdir()
    path.write_text('-- PostgreSQL database dump\n')
    failure = bs.BackupError('psql restore failed', 3)
    monkeypatch.setattr(ac, '_is_admin', lambda _user: True)
    restore = AsyncMock(side_effect=failure)
    monkeypatch.setattr(bs.BackupService, 'restore_backup', restore)
    reply = AsyncMock()
    query = SimpleNamespace(answer=AsyncMock(), edit_message_text=AsyncMock(), from_user=SimpleNamespace(id=1),
                           data=ac._CB_CONFIRM_RESTORE, message=SimpleNamespace(reply_text=reply))
    context = SimpleNamespace(user_data={'pending_restore_path': str(path), 'pending_restore_file': 'synthetic.sql'})
    await ac.handle_restore_confirmation(SimpleNamespace(callback_query=query), context)
    restore.assert_awaited_once_with(str(path))
    assert not path.exists() and not context.user_data
    text = reply.await_args.args[0]
    assert reply.await_count == 1 and 'فشل الاسترجاع' in text and 'بنجاح' not in text
    assert 'رمز خروج الأداة: 3' in text and 'synthetic.sql' not in text
    assert 'BackupError' not in text and 'psql restore failed' not in text


@pytest.mark.asyncio
@pytest.mark.parametrize('rc', [1, 2, -9])
async def test_ambiguous_psql_exit_does_not_assert_rollback(setup, monkeypatch, caplog, rc):
    _patch_exec(monkeypatch, rc=rc)
    dump = setup / 'synthetic.sql'
    dump.write_bytes(GENERATED_HEADER)
    with pytest.raises(bs.RestoreOutcomeUnknown, match='^psql restore outcome unconfirmed$') as exc:
        await bs.BackupService.restore_backup(str(dump))
    assert exc.value.returncode == rc
    assert SECRET not in caplog.text and HOST_MARK not in caplog.text
    assert 'restored successfully' not in caplog.text


@pytest.mark.asyncio
async def test_client_wait_exception_is_ambiguous_and_not_echoed(setup, monkeypatch, caplog):
    dump = setup / 'synthetic.sql'
    dump.write_bytes(GENERATED_HEADER)
    process = SimpleNamespace(communicate=AsyncMock(side_effect=OSError(SECRET)))
    monkeypatch.setattr(bs.asyncio, 'create_subprocess_exec', AsyncMock(return_value=process))
    with pytest.raises(bs.RestoreOutcomeUnknown, match='^psql restore outcome unconfirmed$') as exc:
        await bs.BackupService.restore_backup(str(dump))
    assert exc.value.__cause__ is None and SECRET not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize('committed', [True, False])
async def test_restore_delivery_separate_and_never_retries(setup, monkeypatch, caplog, committed):
    from pathlib import Path
    monkeypatch.chdir(setup)
    path = Path('backups/restore_0123456789abcdef0123456789abcdef.sql')
    path.parent.mkdir()
    path.write_text('-- PostgreSQL database dump\n')
    monkeypatch.setattr(ac, '_is_admin', lambda _user: True)
    result_error = None if committed else bs.RestoreOutcomeUnknown('psql restore outcome unconfirmed', 2)
    restore = AsyncMock(side_effect=result_error)
    monkeypatch.setattr(bs.BackupService, 'restore_backup', restore)
    reply = AsyncMock(side_effect=OSError('Telegram test network failure') if committed else None)
    query = SimpleNamespace(answer=AsyncMock(), edit_message_text=AsyncMock(), from_user=SimpleNamespace(id=1),
                            data=ac._CB_CONFIRM_RESTORE, message=SimpleNamespace(reply_text=reply))
    context = SimpleNamespace(user_data={'pending_restore_path': str(path), 'pending_restore_file': 'synthetic.sql'})
    await ac.handle_restore_confirmation(SimpleNamespace(callback_query=query), context)
    assert not path.exists() and not context.user_data
    restore.assert_awaited_once_with(str(path))
    assert reply.await_count == 1 and 'فشل الاسترجاع' not in reply.await_args.args[0]
    if committed:
        assert 'بنجاح' in reply.await_args.args[0]
        assert 'restore_outcome=committed' in caplog.text and 'Restore failed' not in caplog.text
    else:
        assert 'تعذّر تأكيد نتيجة الاسترجاع' in reply.await_args.args[0]
        assert 'قبل إعادة المحاولة' in reply.await_args.args[0]
        assert 'بنجاح' not in reply.await_args.args[0]
    # A repeated callback does not re-enter either outcome's database operation.
    await ac.handle_restore_confirmation(SimpleNamespace(callback_query=query), context)
    restore.assert_awaited_once_with(str(path))
    assert reply.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('header', [b'-- PostgreSQL database dump\n',
        GENERATED_HEADER.replace(b'pg_dump version 15.20', b'pg_dump version 18.7'),
        GENERATED_HEADER.replace(b'15.20', b'16.2'), GENERATED_HEADER * 2])
async def test_missing_or_mismatched_generated_header_denies_before_target_lookup(setup, monkeypatch, header):
    dump = setup / 'synthetic.sql'
    dump.write_bytes(header if header != GENERATED_HEADER * 2 else header.replace(b'SET statement_timeout = 0;\n', b''))
    execute = AsyncMock()
    monkeypatch.setattr(bs.asyncio, 'create_subprocess_exec', execute)
    with pytest.raises(bs.BackupError, match='generated backup'):
        await bs.BackupService.restore_backup(str(dump))
    bs._backup_server_major.assert_not_awaited()
    execute.assert_not_called()


@pytest.mark.asyncio
async def test_known_target_mismatch_denies_before_starting_restore(setup, monkeypatch):
    dump = setup / 'synthetic.sql'
    dump.write_bytes(GENERATED_HEADER)
    bs._backup_server_major.return_value = 18
    execute = AsyncMock()
    monkeypatch.setattr(bs.asyncio, 'create_subprocess_exec', execute)
    with pytest.raises(bs.BackupError, match='does not match target PostgreSQL version'):
        await bs.BackupService.restore_backup(str(dump))
    execute.assert_not_called()


@pytest.mark.asyncio
async def test_version_probe_uses_only_read_only_command(monkeypatch):
    monkeypatch.setattr(bs, '_backup_client', lambda major, tool: f'client-{major}-{tool}')
    command = AsyncMock(return_value=SimpleNamespace(returncode=0, communicate=AsyncMock(return_value=(b'150020\n', b''))))
    monkeypatch.setattr(bs.asyncio, 'create_subprocess_exec', command)
    assert await bs._backup_server_major({'PGDATABASE': 'synthetic'}) == 15
    args = command.await_args.args
    assert args[0] == 'client-18-psql' and args[-2:] == ('-c', 'SHOW server_version_num') and '-f' not in args
    assert command.await_args.kwargs['stderr'] == asyncio.subprocess.DEVNULL


@pytest.mark.asyncio
async def test_version_probe_exit_during_timeout_cleanup_still_fails_closed(monkeypatch, caplog):
    monkeypatch.setattr(bs, '_backup_client', lambda major, tool: f'client-{major}-{tool}')
    process = SimpleNamespace(returncode=None, communicate=AsyncMock(side_effect=TimeoutError(SECRET)),
                              wait=AsyncMock(return_value=0))

    def already_exited():
        raise ProcessLookupError(SECRET)

    process.kill = already_exited
    monkeypatch.setattr(bs.asyncio, 'create_subprocess_exec', AsyncMock(return_value=process))
    caplog.set_level(logging.DEBUG)
    with pytest.raises(bs.BackupError, match='PostgreSQL backup version could not be verified') as exc:
        await bs._backup_server_major({'PGDATABASE': 'synthetic'})
    process.wait.assert_awaited_once()
    assert 'version probe exited before cleanup' in caplog.text
    assert SECRET not in str(exc.value) and SECRET not in caplog.text
