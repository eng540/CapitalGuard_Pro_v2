"""Bounded retry for the entrypoint Alembic migration (2027-01-01).

Deploy #0ac2c7dc (head b7e0f10c) crash-looped on Hostless: the
boot migration waited on a table lock held by the still-live old
deployment, died on lock/statement timeout, and the platform
restarted it into the same wait -- a silent loop with no named
bound.  A transient lock (the old process finishing a transaction,
a session draining) must not kill the boot, and a permanent lock
must fail named after a bounded budget instead of looping.

Only lock-class failures retry: SQLSTATE 40P01 (deadlock_detected
-- this attempt was chosen as the victim; a fresh attempt on a new
connection is the standard convergence, reviewer 20835), 55P03
(lock_not_available,
our declared lock_timeout) and 57014 (query_canceled, the
statement_timeout bound -- e.g. CREATE INDEX CONCURRENTLY waiting
on old transactions, which lock_timeout does not bound), plus
42701 (duplicate_column) so a racing/second boot that already
applied an ADD COLUMN converges on the idempotent re-run instead
of crashing.  Every other error raises immediately: retrying a
real schema error would only hide it.

The budget is declared, not implicit: attempts and backoff are
module constants (env-overridable for operations/tests), each
attempt and the final exhaustion print one clear line, and the
last error re-raises so the entrypoint still exits non-zero --
no gate is weakened, the migration either completes or the boot
fails named.
"""
from __future__ import annotations

import os
import time

# SQLSTATEs that mean "blocked behind another session", not
# "schema is wrong".
RETRYABLE_SQLSTATES = frozenset(
    {"40P01", "55P03", "57014", "42701"})

DEFAULT_ATTEMPTS = 4
DEFAULT_BACKOFF_SECONDS = 2.0
MAX_BACKOFF_SECONDS = 30.0


def _env_int(name: str, default: int) -> int:
    try:
        return max(1, int(os.environ.get(name, "") or default))
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return max(0.0, float(os.environ.get(name, "") or default))
    except ValueError:
        return default


def migration_attempts() -> int:
    return _env_int("CG_MIGRATION_LOCK_ATTEMPTS", DEFAULT_ATTEMPTS)


def migration_backoff_seconds() -> float:
    return _env_float("CG_MIGRATION_LOCK_BACKOFF_SECONDS",
                      DEFAULT_BACKOFF_SECONDS)


def sqlstate_of(exc: BaseException) -> str | None:
    """SQLSTATE from a DBAPI/SQLAlchemy exception chain, if any.

    psycopg v3 exposes ``sqlstate``, psycopg2 ``pgcode``; SQLAlchemy
    wraps the driver error as ``.orig``.  Walk the whole chain so a
    wrapped lock timeout is still recognised."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        for attr in ("sqlstate", "pgcode"):
            value = getattr(current, attr, None)
            if value:
                return str(value)
        current = (getattr(current, "orig", None)
                   or current.__cause__ or current.__context__)
    return None


def is_retryable_lock_error(exc: BaseException) -> bool:
    return sqlstate_of(exc) in RETRYABLE_SQLSTATES


def run_migration_with_lock_retry(run_once, *, attempts=None,
                                  backoff_seconds=None,
                                  sleep=time.sleep, log=print):
    """Run ``run_once()`` (one full migration attempt on a fresh
    connection), retrying lock-class failures with exponential
    backoff.  Returns run_once's result; re-raises the last error
    when the bounded budget is exhausted, and any non-lock error
    immediately."""
    total = attempts if attempts is not None else migration_attempts()
    delay = (backoff_seconds if backoff_seconds is not None
             else migration_backoff_seconds())
    for attempt in range(1, total + 1):
        try:
            return run_once()
        except Exception as exc:
            state = sqlstate_of(exc)
            if state not in RETRYABLE_SQLSTATES:
                raise
            if attempt >= total:
                log(f"Entrypoint migration: lock-class failure "
                    f"(SQLSTATE {state}) persisted through "
                    f"{total} bounded attempt(s); giving up named "
                    f"instead of crash-looping. Last error: "
                    f"{type(exc).__name__}: {exc}", flush=True)
                raise
            wait = min(delay * (2 ** (attempt - 1)),
                       MAX_BACKOFF_SECONDS)
            log(f"Entrypoint migration: attempt {attempt}/{total} "
                f"blocked by another session's lock (SQLSTATE "
                f"{state}); retrying in {wait:g}s. Error: "
                f"{type(exc).__name__}: {exc}", flush=True)
            if wait:
                sleep(wait)
