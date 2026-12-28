# src/capitalguard/infrastructure/db/backup_service.py
"""
File: src/capitalguard/infrastructure/db/backup_service.py
Version: v2.0.0-PRODUCTION

✅ THE FIX — إصلاح 6 أخطاء حرجة:

BUG-B1: BACKUP_DIR.mkdir() كان عند مستوى الوحدة (يُنفَّذ عند كل import)
         الإصلاح: نُقل داخل create_backup() و_ensure_backup_dir()

BUG-B2: requests.post() (blocking sync) داخل async → يجمّد event loop
         الإصلاح: استبدال بـ httpx.AsyncClient الكاملة async

BUG-B3: pg_dump يستقبل URL بدون -d flag → يفشل مع بعض صيغ الـ URL
         الإصلاح: إضافة "-d" flag صريح قبل الـ connection string

BUG-B4: لا يوجد حذف للنسخ القديمة → يملأ القرص
         الإصلاح: _cleanup_old_backups() تحتفظ بآخر MAX_BACKUPS=7 نسخ

BUG-B5: لا فحص لحجم الملف → Telegram يرفض > 50MB بدون إشعار
         الإصلاح: فحص الحجم وإشعار المدير إذا تجاوز 45MB

BUG-B6: open() + I/O blocking في async context
         الإصلاح: asyncio.to_thread() لكل عمليات I/O المتزامنة

Reviewed-by: Guardian Protocol v1 — 2026-03-15
"""

import os
import asyncio
import gzip
import datetime
import hashlib
import math
import time
from uuid import uuid4
import logging
import re
import shutil
import tempfile
from pathlib import Path
from typing import Dict, Iterator, Optional
from urllib.parse import parse_qsl, unquote, urlsplit
import contextlib

import httpx

from capitalguard.config import settings

logger = logging.getLogger(__name__)
# Cycle-level backup lines must reach the Railway-visible uvicorn error logger (the same pattern
# as the q9 cycle log); this module's own INFO lines never surface there, which hid a successful
# delivery tonight. Delivery/backup logic is unchanged - only the sink these lines use.
cycle_log = logging.getLogger("uvicorn.error.capitalguard.backup")

# ✅ BUG-B1 FIX: لا شيء على مستوى الوحدة — المجلد يُنشأ فقط عند الحاجة
BACKUP_DIR = Path("backups")
MAX_BACKUPS = 7                          # أقصى عدد للنسخ المحفوظة
# F-73: the first scheduled backup runs this long after process start (was 12 h: every redeploy restarted the wait, so a
# day with many deploys took no backup at all). Later backups keep the 12 h cadence.
INITIAL_BACKUP_DELAY_SECONDS = 30 * 60
BACKUP_INTERVAL_SECONDS = 12 * 3600
# A failed attempt re-dumps the whole database over the metered DB
# link; retrying every 30 minutes could move 48 dumps a day. Two
# hours bounds that to 12 while a successful 12h backup is unchanged.
BACKUP_RETRY_SECONDS = 2 * 3600
BACKUP_LEASE_SECONDS = 30 * 60
BACKUP_ATTEMPT_TIMEOUT_SECONDS = 25 * 60  # Keep active work within the recoverable lease.
BACKUP_CLIENT_CLOSE_TIMEOUT_SECONDS = 10.0  # Teardown bound; a proven result never waits on close.
MAX_TELEGRAM_SIZE = 45 * 1024 * 1024    # 45MB (Telegram limit 50MB مع هامش أمان)
# Announced restore bound: the decompressed dump may never exceed this. A gzip container can
# expand far beyond its archive size, so the restore path counts inflated bytes and refuses
# BEFORE any psql client starts - an overflow means no partial restore, ever.
MAX_RESTORE_DECOMPRESSED_BYTES = 2 * 1024 * 1024 * 1024   # 2 GB (current real dump ~0.37 GB)


# ─────────────────────────────────────────────────────────────────
# Internal helpers
# ─────────────────────────────────────────────────────────────────

def _ensure_backup_dir() -> Path:
    """✅ BUG-B1 FIX: إنشاء المجلد عند الحاجة فقط وليس عند الاستيراد."""
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    return BACKUP_DIR


async def _close_backup_client(client, result) -> None:
    """Close the delivery client without letting teardown undo a proven result.

    The delivery outcome is fixed by the receipts (or a definite refusal)
    and published to the caller's delivery_outcome holder before close
    begins, so close is bounded and shielded: a hanging close is abandoned
    after BACKUP_CLIENT_CLOSE_TIMEOUT_SECONDS. Cancellation is NEVER
    swallowed here -- neither the scheduled cycle deadline's nor an
    external shutdown cancel, which are indistinguishable at this point
    and must not be guessed apart. The distinction belongs to the layer
    that owns the deadline: asyncio.timeout converts only its own
    cancellation to TimeoutError (an external cancel stays CancelledError
    and ends the worker), and its handler recovers the proven result from
    the holder instead of reclassifying a confirmed delivery as a cycle
    timeout that denies it. With no proven result published, the timeout
    keeps its honest pre-receipt classification.
    """
    close_task = asyncio.ensure_future(client.aclose())

    def _log_abandoned(task) -> None:
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.warning(
                "Telegram backup client teardown error after %s (%s)",
                result, type(exc).__name__)

    try:
        await asyncio.wait_for(
            asyncio.shield(close_task),
            timeout=BACKUP_CLIENT_CLOSE_TIMEOUT_SECONDS)
    except TimeoutError:
        logger.warning(
            "Telegram backup client close timed out after %s; result stands",
            result)
        close_task.add_done_callback(_log_abandoned)
        close_task.cancel()
    except asyncio.CancelledError:
        # Deadline or shutdown, the cancellation always propagates: the
        # proven result (if any) was already published to the holder
        # before close began, so re-raising loses nothing and a single
        # external cancel really ends the worker.
        close_task.add_done_callback(_log_abandoned)
        close_task.cancel()
        logger.warning(
            "Telegram backup client close interrupted by cancellation "
            "after %s; cancellation propagates, proven result stands",
            result)
        raise
    except Exception as exc:  # noqa: BLE001 - teardown never changes the outcome
        logger.warning(
            "Telegram backup client teardown error after %s (%s)",
            result, type(exc).__name__)


def _cleanup_old_backups() -> None:
    """✅ BUG-B4 FIX: يحذف النسخ القديمة ويحتفظ بآخر MAX_BACKUPS نسخة."""
    try:
        files = sorted(
            list(BACKUP_DIR.glob("backup_pg_*.sql")) + list(BACKUP_DIR.glob("backup_pg_*.sql.gz")),
            key=lambda f: f.stat().st_mtime,
        )
        for old_file in files[:-MAX_BACKUPS]:
            try:
                old_file.unlink()
                logger.info(f"🗑️  Deleted old backup: {old_file.name}")
            except Exception as e:
                logger.warning("Could not delete old backup (%s)", type(e).__name__)
    except Exception as e:
        logger.warning("Cleanup error (%s)", type(e).__name__)


def _gzip_backup(backup_path: Path) -> Path:
    """gzip -9 the same plain dump next to it. Runs in a thread; never deletes the source."""
    gz_path = backup_path.with_name(backup_path.name + ".gz")
    with open(backup_path, "rb") as src_f, gzip.open(gz_path, "wb", compresslevel=9) as gz_f:
        shutil.copyfileobj(src_f, gz_f, length=1024 * 1024)
    return gz_path


def _get_pg_url() -> str:
    """
    ✅ إزالة بادئات SQLAlchemy التي لا تتوافق مع أدوات pg_dump/psql.
    مثال: postgresql+psycopg://... → postgresql://...
    """
    url = str(getattr(settings, "DATABASE_URL", ""))
    for prefix in ("+psycopg", "+asyncpg", "+psycopg2"):
        url = url.replace(prefix, "")
    return url


class BackupError(Exception):
    """Fixed-text backup failure. Never carries DB URL, host, stderr or tool output.

    ``returncode`` is the tool exit code (an int) when the failure came from pg_dump/psql.
    """

    def __init__(self, message: str, returncode: Optional[int] = None):
        super().__init__(message)
        self.returncode = returncode


class RestoreOutcomeUnknown(BackupError):
    """The restore client could not confirm a commit or a failed transaction."""


_SAFE_QUERY_ENV = {
    "sslmode": "PGSSLMODE",
    "sslrootcert": "PGSSLROOTCERT",
    "sslcert": "PGSSLCERT",
    "sslkey": "PGSSLKEY",
    "connect_timeout": "PGCONNECT_TIMEOUT",
}

# F-47 (B14): restore accepts only plain pg_dump output, the one format this service creates.
_PG_DUMP_MARKER = b"PostgreSQL database dump"
_PG_DUMP_HEAD_BYTES = 8192


_GZIP_MAGIC = b"\x1f\x8b"


def _read_dump_head(path: str) -> bytes:
    """The first dump bytes, decompressing a gzip container when present. Raises OSError."""
    with open(path, "rb") as fh:
        raw = fh.read(_PG_DUMP_HEAD_BYTES + 2)
    if raw[:2] == _GZIP_MAGIC:
        # Generated backups are single-member gzip streams of the same plain dump.
        with gzip.open(path, "rb") as gz:
            return gz.read(_PG_DUMP_HEAD_BYTES)
    return raw[:_PG_DUMP_HEAD_BYTES]


def is_pg_dump(path: str) -> bool:
    """True when the file starts like a plain pg_dump script (optionally gzipped). Never raises."""
    try:
        return _PG_DUMP_MARKER in _read_dump_head(path)
    except (OSError, EOFError, gzip.BadGzipFile):
        return False


def _passfile_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace(":", "\\:")


def _parse_pg_url(url: str) -> Dict[str, str]:
    """Split a postgres URL into libpq parts. Raises BackupError (fixed text) when unusable."""
    try:
        parts = urlsplit(url)
        if parts.scheme not in ("postgresql", "postgres"):
            raise ValueError
        db = unquote(parts.path.lstrip("/"))
        if not parts.hostname or not db:
            raise ValueError
        out: Dict[str, str] = {
            "host": parts.hostname,
            "port": str(parts.port or 5432),
            "dbname": db,
        }
        if parts.username:
            out["user"] = unquote(parts.username)
        if parts.password:
            out["password"] = unquote(parts.password)
        for k, v in parse_qsl(parts.query):
            env = _SAFE_QUERY_ENV.get(k)
            if env:
                out["env:" + env] = v
        return out
    except Exception:
        raise BackupError("invalid database configuration") from None


# Exact names plus locale prefixes the child needs to run. Everything else in the
# bot environment (tokens, API keys, PG* overrides, service files) is NOT inherited.
_CHILD_ENV_KEEP = ("PATH", "LANG", "LANGUAGE", "TZ", "TMPDIR")


def _minimal_child_env() -> Dict[str, str]:
    env: Dict[str, str] = {}
    for k, v in os.environ.items():
        if k in _CHILD_ENV_KEEP or k.startswith("LC_"):
            env[k] = v
    return env


@contextlib.contextmanager
def _libpq_env(url: str) -> Iterator[Dict[str, str]]:
    """Yield a subprocess environment carrying the connection WITHOUT any argv secret.

    Host, port, user, db go in PG* variables. The password goes in a 0600 passfile
    inside a 0700 temp dir that is removed on exit (never in argv, never in logs).
    """
    info = _parse_pg_url(url)
    tmpdir = tempfile.mkdtemp(prefix="cg_pg_")
    try:
        os.chmod(tmpdir, 0o700)
        env = _minimal_child_env()
        env["PGHOST"] = info["host"]
        env["PGPORT"] = info["port"]
        env["PGDATABASE"] = info["dbname"]
        if "user" in info:
            env["PGUSER"] = info["user"]
        for k, v in info.items():
            if k.startswith("env:"):
                env[k[4:]] = v
        if "password" in info:
            passfile = os.path.join(tmpdir, "pgpass")
            fd = os.open(passfile, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write(
                    ":".join(
                        [
                            "*", "*", "*", "*",
                            _passfile_escape(info["password"]),
                        ]
                    )
                    + "\n"
                )
            env["PGPASSFILE"] = passfile
        yield env
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


_SUPPORTED_BACKUP_MAJORS = frozenset({15, 18})
_BACKUP_CLIENT_ROOT = Path("/usr/lib/postgresql")
_BACKUP_VERSION_TIMEOUT = 8


def _backup_client(major: int, tool: str) -> str:
    if major not in _SUPPORTED_BACKUP_MAJORS or tool not in ('pg_dump', 'psql'):
        raise BackupError("unsupported PostgreSQL backup version")
    path = _BACKUP_CLIENT_ROOT / str(major) / 'bin' / tool
    if not os.access(path, os.X_OK):
        raise BackupError("matching PostgreSQL backup client unavailable")
    return str(path)


def _generated_dump_major(path: str) -> int:
    """Generated plain dump header only; never load or log its SQL or rows."""
    try:
        prefix = _read_dump_head(path)
    except (OSError, EOFError, gzip.BadGzipFile):
        raise BackupError("generated backup header could not be read") from None
    header = prefix.split(b'\nSET ', 1)[0]
    if _PG_DUMP_MARKER not in header:
        raise BackupError("restore refused: not a pg_dump file")
    server = re.findall(rb'^-- Dumped from database version ([0-9]{1,2})\.[0-9]+\b[^\r\n]*$', header, re.MULTILINE)
    writer = re.findall(rb'^-- Dumped by pg_dump version ([0-9]{1,2})\.[0-9]+\b[^\r\n]*$', header, re.MULTILINE)
    if len(server) != 1 or len(writer) != 1:
        raise BackupError("generated backup version header is incomplete")
    major = int(server[0])
    if major not in _SUPPORTED_BACKUP_MAJORS or major != int(writer[0]):
        raise BackupError("generated backup client and source versions are incompatible")
    return major


async def _backup_server_major(env: Dict[str, str]) -> int:
    """The bootstrap client only reads the configured server version; it never runs a dump."""
    try:
        proc = await asyncio.create_subprocess_exec(
            _backup_client(18, 'psql'), '-X', '-w', '-Atq', '-v', 'ON_ERROR_STOP=1',
            '-c', 'SHOW server_version_num', stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, env=env,
        )
    except OSError:
        raise BackupError("PostgreSQL backup version check could not start") from None
    try:
        raw, _ = await asyncio.wait_for(proc.communicate(), timeout=_BACKUP_VERSION_TIMEOUT)
    except (TimeoutError, OSError):
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                logger.debug("PostgreSQL backup version probe exited before cleanup")
            await proc.wait()
        raise BackupError("PostgreSQL backup version could not be verified") from None
    value = (raw or b'').strip()
    if proc.returncode != 0 or not value.isdigit() or not 5 <= len(value) <= 6:
        raise BackupError("PostgreSQL backup version could not be verified")
    major = int(value) // 10000
    if major not in _SUPPORTED_BACKUP_MAJORS:
        raise BackupError("unsupported PostgreSQL backup version")
    return major


def _same_session_version_guard(major: int) -> str:
    # Runs before the dump's first statement on the exact restore connection.
    # The earlier read cannot certify the connection after a routing/upgrade change.
    assert major in _SUPPORTED_BACKUP_MAJORS
    return (
        "SELECT 1 / ((current_setting('server_version_num')::integer / 10000 "
        f"= {major})::integer);\n"
    )


async def _read_file_bytes(path: str) -> bytes:
    """✅ BUG-B6 FIX: قراءة الملف في thread منفصل لتجنب blocking."""
    def _read() -> bytes:
        with open(path, "rb") as f:
            return f.read()
    return await asyncio.to_thread(_read)


# ─────────────────────────────────────────────────────────────────
# BackupService
# ─────────────────────────────────────────────────────────────────

class BackupService:

    @staticmethod
    async def create_backup() -> str:
        """
        ✅ ينشئ نسخة احتياطية كاملة لـ PostgreSQL (Supabase) بشكل غير متزامن.
        يستخدم عميل pg_dump المطابق لإصدار الخادم المدعوم.
        يُنظِّف النسخ القديمة تلقائياً بعد النجاح.

        Returns:
            str: المسار الكامل لملف .sql المنشأ.

        Raises:
            Exception: عند فشل pg_dump مع تفاصيل الخطأ.
        """
        # ✅ BUG-B1 FIX: إنشاء المجلد عند الحاجة فقط
        backup_dir = _ensure_backup_dir()
        connection = _get_pg_url()
        _parse_pg_url(connection)  # fail early, fixed-text error

        timestamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        backup_path = backup_dir / f"backup_pg_{timestamp}.sql"

        with _libpq_env(connection) as env:
            major = await _backup_server_major(env)
            cmd = [
                _backup_client(major, 'pg_dump'), '-w', '-f', str(backup_path),
                '-c', '--no-owner', '--no-privileges', '--if-exists',
            ]
            logger.info("Starting pg_dump for PostgreSQL major %d", major)
            process = await asyncio.create_subprocess_exec(
                *cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL, env=env,
            )
            try:
                await process.communicate()
            except asyncio.CancelledError:
                with contextlib.suppress(ProcessLookupError):
                    process.kill()
                await process.wait()
                backup_path.unlink(missing_ok=True)
                raise

        if process.returncode != 0:
            logger.error("pg_dump failed (code %s)", process.returncode)
            try:
                backup_path.unlink()
            except OSError as unlink_exc:
                logger.warning("partial backup cleanup failed (%s)", type(unlink_exc).__name__)
            raise BackupError("pg_dump failed", process.returncode)

        try:
            if _generated_dump_major(str(backup_path)) != major:
                raise BackupError("generated backup version changed during dump")
        except BackupError:
            backup_path.unlink(missing_ok=True)
            raise

        file_size = backup_path.stat().st_size
        cycle_log.info(
            f"✅ Backup created: {backup_path.name} "
            f"({file_size / 1024 / 1024:.1f} MB)"
        )

        # F-84: deliver through the existing Telegram path by shrinking the same dump.
        # Plain SQL compresses well below the 45 MB send cap; a compression failure
        # never loses the backup - the plain file keeps the old skip-and-notify path.
        try:
            gz_path = await asyncio.to_thread(_gzip_backup, backup_path)
            if _generated_dump_major(str(gz_path)) == major:
                backup_path.unlink(missing_ok=True)
                cycle_log.info(
                    f"✅ Backup compressed: {gz_path.name} "
                    f"({gz_path.stat().st_size / 1024 / 1024:.1f} MB)"
                )
                backup_path = gz_path
            else:
                gz_path.unlink(missing_ok=True)
                logger.warning("compressed backup header mismatch; keeping plain dump")
        except Exception as gz_exc:  # noqa: BLE001
            # A partial .gz must never linger: cleanup counts it, and a corrupt container
            # must not reach the restore acceptance checks.
            backup_path.with_name(backup_path.name + ".gz").unlink(missing_ok=True)
            logger.warning("backup compression skipped (%s)", type(gz_exc).__name__)

        # ✅ BUG-B4 FIX: تنظيف النسخ القديمة
        await asyncio.to_thread(_cleanup_old_backups)

        return str(backup_path)

    @staticmethod
    async def restore_backup(backup_file_path: str) -> None:
        """
        يسترجع قاعدة البيانات من ملف .sql.
        ⚠️ تحذير: يُنفَّذ فقط بعد تأكيد مزدوج من المدير (راجع admin_commands.py).

        Raises:
            Exception: عند فشل psql مع تفاصيل الخطأ.
        """
        major = _generated_dump_major(backup_file_path)
        connection = _get_pg_url()
        _parse_pg_url(connection)

        restore_path = backup_file_path
        if await asyncio.to_thread(is_pg_dump, backup_file_path) and str(backup_file_path).endswith(".gz"):
            # Same restore path, on a temporary plain copy of the same dump - bounded while
            # inflating: crossing the announced cap raises before psql ever runs, and the
            # partial temp file is removed in the same except path.
            def _inflate() -> str:
                fd, tmp = tempfile.mkstemp(prefix="restore_inflate_", suffix=".sql", dir=tempfile.gettempdir())
                written = 0
                try:
                    with os.fdopen(fd, "wb") as out_f, gzip.open(backup_file_path, "rb") as gz_f:
                        while True:
                            chunk = gz_f.read(1024 * 1024)
                            if not chunk:
                                break
                            written += len(chunk)
                            if written > MAX_RESTORE_DECOMPRESSED_BYTES:
                                raise BackupError("decompressed backup exceeds the announced restore size cap")
                            out_f.write(chunk)
                except Exception:
                    with contextlib.suppress(OSError):
                        os.unlink(tmp)
                    raise
                return tmp
            restore_path = await asyncio.to_thread(_inflate)
        elif os.path.getsize(backup_file_path) > MAX_RESTORE_DECOMPRESSED_BYTES:
            raise BackupError("decompressed backup exceeds the announced restore size cap")
        try:
            return await BackupService._restore_plain(restore_path, major, connection)
        finally:
            if restore_path != backup_file_path:
                with contextlib.suppress(OSError):
                    os.unlink(restore_path)

    @staticmethod
    async def _restore_plain(backup_file_path: str, major: int, connection: str) -> None:
        with _libpq_env(connection) as env:
            if await _backup_server_major(env) != major:
                raise BackupError("generated backup does not match target PostgreSQL version")
            cmd = [
                _backup_client(major, 'psql'), '-X', '-w', '--single-transaction',
                '-v', 'ON_ERROR_STOP=1', '-f', '-', '-f', backup_file_path,
            ]
            logger.info("Starting psql restore for PostgreSQL major %d", major)
            try:
                process = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                    env=env,
                )
            except OSError:
                # No psql process started, so the target was not touched here.
                raise BackupError("psql restore could not start") from None
            try:
                await process.communicate(input=_same_session_version_guard(major).encode("ascii"))
            except Exception:
                logger.error("psql restore outcome unconfirmed: client wait failed")
                raise RestoreOutcomeUnknown("psql restore outcome unconfirmed") from None

        if process.returncode == 3:
            # With ON_ERROR_STOP and a single transaction for generated dumps,
            # this is a reported SQL/script failure, not a lost connection.
            logger.error("psql restore failed (code 3)")
            raise BackupError("psql restore failed", 3)
        if process.returncode != 0:
            # In particular a connection loss can happen while COMMIT is in flight.
            # Do not infer rollback or retry just because the client did not see success.
            logger.error("psql restore outcome unconfirmed (code %s)", process.returncode)
            raise RestoreOutcomeUnknown("psql restore outcome unconfirmed", process.returncode)

        logger.info("✅ Database restored successfully.")

    @staticmethod
    async def send_backup_to_telegram(
        backup_path: str,
        token: str,
        admin_id: str,
        caption: str = "📦 نسخة احتياطية",
        *,
        delivery_outcome: dict | None = None,
    ) -> str:
        """
        ✅ BUG-B2 FIX: إرسال الملف عبر httpx.AsyncClient (غير متزامن بالكامل).
        ✅ BUG-B5 FIX: فحص حجم الملف قبل الإرسال.
        ✅ BUG-B6 FIX: قراءة الملف عبر asyncio.to_thread.

        Returns:
            "SENT" only when the whole backup (single file, or every part
            plus the completion manifest) is confirmed delivered;
            "PARTIAL" when at least one part was confirmed but delivery
            definitely did not complete; "NOT_SENT" when nothing was
            confirmed and non-delivery is definite (an HTTP refusal, or a
            transport failure before the request could reach Telegram);
            "UNCERTAIN" when nothing was confirmed but an ambiguous
            transport failure after the request started, or an HTTP 200
            whose receipt cannot be confirmed (unreadable JSON, or no
            valid message_id without an explicit ok:false refusal),
            means the backup may still have arrived;
            "PARTIAL_UNCERTAIN" when some parts were confirmed and the
            rest is ambiguous in the same way. Losing the confirmation
            is not proof of non-delivery; only an explicit refusal
            (HTTP status != 200, or ok:false) is definite.
            A partial or uncertain delivery must never be reported as
            definitely not sent, and a confirmed delivery is fixed at
            the moment its last receipt arrives -- a later client-close
            error, a hanging close, or the cycle deadline firing during
            teardown cannot un-deliver it or turn it into a timeout.
            When delivery_outcome is given, the fixed result is published
            to it (delivery_outcome["result"]) before client teardown
            begins -- without exception, including a result fixed by
            classifying a transport failure, which is therefore
            classified inside the client context rather than in a
            handler outside it that only runs after the close wait --
            so the deadline owner's TimeoutError handler can recover it
            while cancellation itself always propagates: an external
            shutdown cancel during teardown still ends the worker
            instead of being mistaken for the cycle deadline.
        """
        confirmed = 0
        # Definite terminal outcome, fixed inside the client context as
        # soon as the last receipt (or a definite refusal) is known.
        result = None
        # True only while a sendDocument request is in flight; it stays
        # True if that request raises, so the handler below can tell an
        # ambiguous in-flight failure from a file/client-close failure.
        in_flight = False

        def publish_result() -> None:
            # Fix the proven outcome in the caller's holder the moment it
            # is known and before any teardown await, so a deadline (or
            # shutdown) interrupting teardown cannot lose it.
            if delivery_outcome is not None and result is not None:
                delivery_outcome["result"] = result
        try:
            size = os.path.getsize(backup_path)
        except OSError as exc:
            logger.error("Backup artifact unavailable (%s)", type(exc).__name__)
            return "NOT_SENT"
        if size <= 0:
            return "NOT_SENT"
        file_name = Path(backup_path).name
        url = f"https://api.telegram.org/bot{token}/sendDocument"
        # Transport failures that prove the request never reached
        # Telegram: no connection (ConnectError/ConnectTimeout), no
        # pooled connection was ever acquired (PoolTimeout), or the
        # request was never validly formed/sent (LocalProtocolError/
        # UnsupportedProtocol). Every other in-flight transport failure
        # (read/write timeout or error, remote protocol error, decoding
        # error, raw OSError) can happen after Telegram received the
        # document, so it proves neither delivery nor non-delivery.
        definite_not_sent = (
            httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout,
            httpx.LocalProtocolError, httpx.UnsupportedProtocol,
        )

        def classify_delivery_error(exc) -> None:
            # The single classification of a delivery-path failure. It
            # runs inside the client context (see delivery_client), the
            # moment the failure is known and before any close wait, so
            # the classified result is published to delivery_outcome
            # before teardown without exception: a deadline firing
            # during a hanging close after e.g. a ReadTimeout recovers
            # UNCERTAIN/PARTIAL_UNCERTAIN, never CYCLE_TIMEOUT denying
            # possible delivery. The handler outside the context reuses
            # this same classification for a failure raised outside it
            # (client construction); there is no second classification.
            nonlocal result
            if result is not None:
                # The outcome was already fixed by confirmed receipts or
                # a definite refusal; a later failure does not change
                # what Telegram already confirmed or refused.
                logger.warning(
                    "Telegram backup client teardown error after %s (%s)",
                    result, type(exc).__name__)
            elif in_flight and not isinstance(exc, definite_not_sent):
                logger.error("Telegram backup delivery unconfirmed (%s)", type(exc).__name__)
                result = "PARTIAL_UNCERTAIN" if confirmed else "UNCERTAIN"
            else:
                logger.error("Telegram backup delivery error (%s)", type(exc).__name__)
                result = "PARTIAL" if confirmed else "NOT_SENT"

        async def send_document(client, name, payload, message):
            # True: receipt confirmed. False: explicit refusal (HTTP
            # status != 200, or ok:false) -- definite non-delivery.
            # None: HTTP 200 without a confirmable receipt (unreadable
            # JSON, or no valid message_id and no explicit refusal) --
            # the document may have arrived; losing the confirmation
            # proves neither delivery nor non-delivery. in_flight stays
            # True until the receipt is classified, so a transport or
            # decoding failure while reading it is ambiguous, not definite.
            nonlocal in_flight
            in_flight = True
            response = await client.post(url, data={"chat_id": admin_id, "caption": message},
                files={"document": (name, payload, "application/octet-stream")})
            if response.status_code != 200:
                in_flight = False
                logger.error("Telegram backup delivery failed: HTTP %s", response.status_code)
                return False
            try:
                receipt = response.json()
                if not isinstance(receipt, dict):
                    raise TypeError("receipt is not an object")
                if receipt.get("ok") is False:
                    in_flight = False
                    logger.error("Telegram backup delivery refused: ok=false")
                    return False
                result_obj = receipt.get("result")
                message_id = result_obj.get("message_id") if isinstance(result_obj, dict) else None
                confirmed_receipt = (
                    receipt.get("ok") is True
                    and type(message_id) is int and message_id > 0)
            except (AttributeError, ValueError, TypeError):
                confirmed_receipt = False
            in_flight = False
            if not confirmed_receipt:
                logger.error("Telegram backup delivery unconfirmed: HTTP 200 without a valid receipt")
                return None
            return True

        @contextlib.asynccontextmanager
        async def delivery_client():
            # Classify a delivery-path failure HERE, inside the context
            # and before the close wait in finally: the exception is
            # delivered at the yield point while confirmed/in_flight
            # still describe the failed request, and classifying only
            # in a handler outside the context would run after teardown
            # -- a hanging close past the cycle deadline would then
            # reclassify a possibly-delivered backup (ReadTimeout) as
            # CYCLE_TIMEOUT. Cancellation is not caught here and always
            # propagates; with no classification fixed (a hang before
            # any receipt) the deadline keeps its honest CYCLE_TIMEOUT.
            # Then publish the fixed outcome BEFORE teardown and close
            # through _close_backup_client: a hanging close is bounded,
            # and a deadline/shutdown cancel during close propagates
            # without discarding the proven result (the deadline
            # handler recovers it from the holder).
            client = httpx.AsyncClient(timeout=120.0)
            try:
                yield client
            except (httpx.RequestError, OSError) as exc:
                classify_delivery_error(exc)
            finally:
                publish_result()
                await _close_backup_client(client, result)

        try:
            async with delivery_client() as client:
                if size <= MAX_TELEGRAM_SIZE:
                    payload = await _read_file_bytes(backup_path)
                    # CG-A08: the normal single-file delivery must carry the same
                    # declared fingerprint the split path puts in its manifest,
                    # so the delivered artifact is verifiable before restore.
                    digest = hashlib.sha256(payload).hexdigest()
                    cycle_log.info("Backup fingerprint: %s bytes=%d sha256=%s", file_name, len(payload), digest)
                    message = f"{caption} الحجم {len(payload)} بايت. تحقق من اكتمال الملف قبل الاسترجاع."
                    outcome = await send_document(client, file_name, payload, message)
                    if outcome is True:
                        confirmed += 1
                        result = "SENT"
                    elif outcome is None:
                        result = "UNCERTAIN"
                    else:
                        result = "NOT_SENT"
                else:
                    # Split the existing artifact, not the SQL stream. No partial set gets a completion marker.
                    # Bounded parts allow normal Telegram delivery on the same admin route, without a new host.
                    count = math.ceil(size / MAX_TELEGRAM_SIZE)
                    if count > 64:
                        logger.warning("Backup exceeds the bounded Telegram part count")
                        result = "NOT_SENT"
                    else:
                        digest = hashlib.sha256()
                        uploaded = 0
                        parts = []
                        # None while every part is confirmed; then
                        # "definite" (explicit refusal / local file
                        # defect) or "uncertain" (200, receipt lost).
                        failure = None
                        with open(backup_path, "rb") as stream:
                            for index in range(1, count + 1):
                                payload = await asyncio.to_thread(stream.read, MAX_TELEGRAM_SIZE)
                                if not payload:
                                    failure = "definite"
                                    break
                                part = f"{file_name}.part{index:03d}-of-{count:03d}"
                                digest.update(payload)
                                uploaded += len(payload)
                                outcome = await send_document(client, part, payload,
                                        f"{caption} ({index}/{count}). لا تستخدم الأجزاء قبل استلام بيان الاكتمال.")
                                if outcome is not True:
                                    failure = "uncertain" if outcome is None else "definite"
                                    break
                                confirmed += 1
                                parts.append(part)
                            if failure is None and (uploaded != size or await asyncio.to_thread(stream.read, 1)):
                                failure = "definite"
                        if failure == "uncertain":
                            result = "PARTIAL_UNCERTAIN" if confirmed else "UNCERTAIN"
                        elif failure is not None:
                            result = "PARTIAL" if confirmed else "NOT_SENT"
                        else:
                            # Concatenate into the existing .sql(.gz), verify SHA-256, then use the existing restore workflow.
                            digest_hex = digest.hexdigest()
                            cycle_log.info("Backup fingerprint: %s bytes=%d sha256=%s parts=%d",
                                           file_name, size, digest_hex, count)
                            manifest = ("بيان اكتمال النسخة الاحتياطية\n"
                                        f"الحجم الكلي {size} بايت\n"
                                        f"بصمة التحقق SHA-256: {digest_hex}\n"
                                        "اجمع الأجزاء بالترتيب ثم تحقق من البصمة قبل الاسترجاع.\n"
                                        "الأجزاء بالترتيب:\n"
                                        + "\n".join(parts) + "\n").encode("utf-8")
                            outcome = await send_document(client, f"{file_name}.complete.txt", manifest,
                                    "اكتمل إرسال النسخة. اجمع الأجزاء بالترتيب كما في بيان الاكتمال قبل الاسترجاع.")
                            if outcome is True:
                                confirmed += 1
                                result = "SENT"
                                cycle_log.info("Backup delivery complete: %s parts plus manifest", count)
                            elif outcome is None:
                                # Parts confirmed, manifest receipt lost:
                                # it may have completed -- never PARTIAL.
                                result = "PARTIAL_UNCERTAIN" if confirmed else "UNCERTAIN"
                            else:
                                result = "PARTIAL" if confirmed else "NOT_SENT"
        except (httpx.RequestError, OSError) as e:
            # Only a failure raised outside the client context (client
            # construction) reaches here; a delivery-path failure was
            # already classified inside the context, before teardown.
            # Same single classification either way.
            classify_delivery_error(e)
        # Also publish a result fixed by the handler above before
        # returning, so a deadline firing during the caller's notice
        # still recovers it.
        publish_result()
        if result == "SENT":
            cycle_log.info("✅ Backup sent to Telegram admin")
        return result


# ─────────────────────────────────────────────────────────────────
# Background loop
# ─────────────────────────────────────────────────────────────────

async def _notify_admin(token: str, admin_id: str, text: str) -> None:
    """Plain-text notice to the admin (no file, no data). Never raises: a failed notice must not stop the loop."""
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                data={"chat_id": admin_id, "text": text},
            )
        if response.status_code != 200:
            logger.warning("auto_backup_loop: admin notice rejected: HTTP %s", response.status_code)
    except Exception as exc:  # noqa: BLE001
        logger.warning("auto_backup_loop: admin notice failed (%s)", type(exc).__name__)


async def _delivery_cycle_outcome(sent: str, token: str, admin_id: str,
                                  previous_notice: str | None) -> str | None:
    """Map a proven delivery result to the cycle outcome, with its notice.

    Single mapping used by the normal cycle path and by the deadline
    handler recovering a result that was proven before teardown was
    interrupted, so both classify and notify identically.
    """
    if sent == "SENT":
        return None
    if sent in ("UNCERTAIN", "PARTIAL_UNCERTAIN"):
        # Delivery is unconfirmed, not disproven: the notice must never
        # claim the backup was not sent.
        cycle_log.warning("auto_backup_loop: backup delivery unconfirmed; it may have arrived")
        if previous_notice != "DELIVERY_UNCERTAIN":
            await _notify_admin(token, str(admin_id),
                "⚠️ النسخة الاحتياطية التلقائية أُنشئت، وتعذّر تأكد وصولها كاملة إلى تيليجرام؛ "
                "قد تكون وصلت أو بقيت ناقصة. تحقق مما وصلك قبل إعادة الإرسال، "
                "ولا تستخدم أجزاء دون بيان الاكتمال.")
        return "DELIVERY_UNCERTAIN"
    cycle_log.warning("auto_backup_loop: backup created but not delivered; no complete Telegram copy")
    if previous_notice != "DELIVERY_FAILED":
        await _notify_admin(token, str(admin_id), "⚠️ النسخة الاحتياطية أُنشئت لكنها لم تُرسل كاملة إلى تيليجرام. راجع سجل الإرسال؛ لا تستخدم أجزاء ناقصة.")
    return "DELIVERY_FAILED"


async def run_backup_cycle(token: str, admin_id: str, *, previous_notice: str | None = None,
                           delivery_outcome: dict | None = None) -> str | None:
    """Run one cycle and return the failed stage, or None after verified delivery.

    delivery_outcome, when given, receives the proven delivery result
    before client teardown (see send_backup_to_telegram), so the
    deadline owner's TimeoutError handler can recover it; cancellation
    itself is never swallowed on this path.
    """
    cycle_log.info("auto_backup_loop: Starting scheduled backup...")
    try:
        backup_path = await BackupService.create_backup()
    except Exception as exc:
        cycle_log.error("auto_backup_loop: backup creation failed (%s)", type(exc).__name__)
        if previous_notice != "CREATE_FAILED":
            await _notify_admin(token, str(admin_id), "⚠️ فشلت النسخة الاحتياطية التلقائية. راجع السجل.")
        return "CREATE_FAILED"
    sent = await BackupService.send_backup_to_telegram(
        backup_path=backup_path, token=token, admin_id=str(admin_id), caption="✅ أُنشئت النسخة الاحتياطية التلقائية وأُرسلت إليك.",
        delivery_outcome=delivery_outcome,
    )
    return await _delivery_cycle_outcome(sent, token, str(admin_id), previous_notice)


def _next_backup(now: int) -> tuple[int, str | None, str | None]:
    """Initialize one due time; claim it temporarily without marking a backup delivered."""
    from sqlalchemy import or_, select, update
    from .models.base import SessionLocal
    from .models.backup_schedule import BackupSchedule as Schedule

    with SessionLocal.begin() as session:
        session.execute(update(Schedule).where(Schedule.id == 1, Schedule.due_epoch == 0)
                        .values(due_epoch=now + INITIAL_BACKUP_DELAY_SECONDS))
        row = session.execute(select(Schedule.due_epoch, Schedule.lease_until, Schedule.last_notice_kind)
                              .where(Schedule.id == 1)).one()
        due = max(row.due_epoch, row.lease_until or 0)
        if due > now:
            return due, None, None
        token = uuid4().hex
        lease_until = now + BACKUP_LEASE_SECONDS
        claimed = session.execute(update(Schedule).where(
            Schedule.id == 1, Schedule.due_epoch == row.due_epoch,
            or_(Schedule.lease_until.is_(None), Schedule.lease_until <= now),
        ).values(lease_until=lease_until, lease_token=token)).rowcount
        if claimed != 1:
            return now + 30, None, None
        if row.lease_until is not None:
            cycle_log.warning("auto_backup_loop: expired attempt recovered; no confirmed completion was recorded")
        return lease_until, token, row.last_notice_kind


def _finish_backup(token: str, now: int, outcome: str | None) -> int | None:
    """Only verified delivery starts the 12-hour clock; failure gets the short retry."""
    from sqlalchemy import update
    from .models.base import SessionLocal
    from .models.backup_schedule import BackupSchedule as Schedule

    success = outcome is None
    due = now + (BACKUP_INTERVAL_SECONDS if success else BACKUP_RETRY_SECONDS)
    values = dict(due_epoch=due, lease_until=None, lease_token=None, last_notice_kind=outcome)
    if success:
        values["delivered_epoch"] = now
    with SessionLocal.begin() as session:
        rows = session.execute(update(Schedule).where(Schedule.id == 1, Schedule.lease_token == token,
                                                       Schedule.lease_until > now).values(**values)).rowcount
        return due if rows == 1 else None


def auto_backup_disabled() -> bool:
    """Emergency brake: CG_AUTO_BACKUP_DISABLED=1 stops scheduled dumps.

    A dump moves the whole database over the metered DB link (~0.37 GB);
    when the transfer quota is nearly exhausted one scheduled backup can
    suspend the database. Manual admin backup stays available.
    """
    return (os.getenv("CG_AUTO_BACKUP_DISABLED") or "").strip() == "1"


async def auto_backup_loop() -> None:
    if auto_backup_disabled():
        logger.warning("auto_backup_loop: disabled by CG_AUTO_BACKUP_DISABLED")
        return
    token = getattr(settings, "TELEGRAM_BOT_TOKEN", None)
    admin_id = getattr(settings, "TELEGRAM_ADMIN_CHAT_ID", None)
    if not token or not admin_id:
        logger.warning("auto_backup_loop: automatic delivery is not configured")
        return
    cycle_log.info("auto_backup_loop: started; using the database backup schedule")
    while True:
        now = int(time.time())
        try:
            due, claim, previous = await asyncio.to_thread(_next_backup, now)
            if claim is not None:
                # Proven delivery result, published before client teardown.
                # asyncio.timeout converts ONLY its own cancellation to
                # TimeoutError; an external shutdown cancel stays
                # CancelledError, propagates out of the loop, and ends the
                # worker with a single cancel -- it is never recovered or
                # reclassified here.
                delivery_outcome: dict = {}
                try:
                    async with asyncio.timeout(BACKUP_ATTEMPT_TIMEOUT_SECONDS):
                        outcome = await run_backup_cycle(
                            token, str(admin_id), previous_notice=previous,
                            delivery_outcome=delivery_outcome)
                except TimeoutError:
                    proven = delivery_outcome.get("result")
                    if proven is not None:
                        # The deadline fired after the outcome was proven
                        # (e.g. during client teardown): the proven result
                        # stands with its own classification and notice --
                        # never CYCLE_TIMEOUT denying a confirmed delivery.
                        cycle_log.warning(
                            "auto_backup_loop: attempt deadline fired after "
                            "proven delivery result %s; result stands", proven)
                        outcome = await _delivery_cycle_outcome(
                            proven, token, str(admin_id), previous)
                    else:
                        outcome = "CYCLE_TIMEOUT"
                        cycle_log.warning("auto_backup_loop: attempt timed out before confirmed delivery")
                        if previous != outcome:
                            await _notify_admin(token, str(admin_id), "⚠️ انتهت مهلة النسخ الاحتياطي قبل وصول نسخة مؤكدة؛ ستُعاد المحاولة.")
                finished = await asyncio.to_thread(_finish_backup, claim, int(time.time()), outcome)
                if finished is not None:
                    due = finished
            await asyncio.sleep(max(1, due - int(time.time())))
        except Exception as exc:
            # Fail closed on an unavailable schedule instead of rearming from worker uptime.
            cycle_log.warning("auto_backup_loop: schedule or cycle unavailable (%s)", type(exc).__name__)
            await asyncio.sleep(60)
