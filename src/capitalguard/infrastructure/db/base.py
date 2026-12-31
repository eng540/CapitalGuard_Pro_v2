# src/capitalguard/infrastructure/db/base.py
"""The one database engine, declarative base and session factory (CG-A06).

Before this unification three modules each created their own engine for the
same database with different connection arguments: this module (pooler-safe
``prepare_threshold=None``, pool pre-ping/recycle), ``models/base.py`` (none
of those) and ``uow.py`` (TCP keepalives, no pooler fix, longer recycle).
Which pool a query used depended on which import path the caller took, and
the two ``Base`` classes were distinct metadata registries. There is now a
single engine carrying the union of the proven settings, a single ``Base``,
and ``models/base.py`` / ``uow.py`` re-export or bind to them; no caller
changes its import path or session semantics.
"""

from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from capitalguard.config import settings

from .json_codec import dumps_decimal_json

# Connection arguments: the union of the three former engines, split by
# driver (reviewer blocker 15060: prepare_threshold is a psycopg v3 option
# psycopg2 rejects at connect time, and plain postgresql:// defaults to the
# psycopg2 dialect in SQLAlchemy, so it must not be passed there; the former
# uow engine, which had no prepare_threshold, was the path that worked on
# psycopg2 and unification must not regress it).
# - SQLite: check_same_thread=False (tests/dev share connections across threads).
# - PostgreSQL: TCP keepalives (libpq, both drivers) keep idle pooled
#   connections from being dropped silently; psycopg v3 additionally gets
#   prepare_threshold=None, disabling server-side prepared statements that
#   transaction poolers (PgBouncer/Supabase) reject.
#
# Bounded waits (2026-12-27 loop stall: a synchronous DB wait parked the
# alert loop thread for 127-146s; CPU/memory were idle, the wait was the
# fault). Every wait this engine can enter is now bounded:
# - connect_timeout: a fresh connection to a dead/slow endpoint fails in
#   seconds instead of the libpq/OS default (effectively unbounded).
# - keepalives tightened (10s idle, 5s interval, 3 probes): a pooled
#   connection whose peer vanished is detected in ~25s, so pool_pre_ping
#   checkout cannot park on it for minutes.
# - pool_timeout: waiting for a free pooled connection fails after 10s
#   (SQLAlchemy default is 30s) instead of queueing behind stuck holders.
# - statement/lock timeouts are applied per transaction with SET LOCAL
#   (see _apply_transaction_timeouts): startup `options=-c ...` is
#   rejected by transaction poolers (Neon PgBouncer), and session-level
#   SET leaks across pooled clients; SET LOCAL is the pooler-safe form
#   already used by the bounded-read paths in this codebase. A path that
#   sets its own tighter SET LOCAL afterwards still wins.
CONNECT_TIMEOUT_SECONDS = 5
POOL_TIMEOUT_SECONDS = 10
STATEMENT_TIMEOUT_MS = 30_000
LOCK_TIMEOUT_MS = 10_000


def connect_args_for(database_url: str) -> dict:
    if database_url.startswith("sqlite"):
        return {"check_same_thread": False}
    args = {
        "connect_timeout": CONNECT_TIMEOUT_SECONDS,
        "keepalives": 1,
        "keepalives_idle": 10,
        "keepalives_interval": 5,
        "keepalives_count": 3,
    }
    if database_url.startswith(("postgresql+psycopg://", "postgres+psycopg://")):
        args["prepare_threshold"] = None
    return args


connect_args = connect_args_for(settings.DATABASE_URL)

# Pool sizing is a deployment-profile setting (defaults preserve the
# former implicit 5+10); SQLite test/dev pools do not accept it.
_pool_kwargs = {} if settings.DATABASE_URL.startswith("sqlite") else {
    "pool_size": settings.DB_POOL_SIZE,
    "max_overflow": settings.DB_MAX_OVERFLOW,
}
engine = create_engine(
    settings.DATABASE_URL,
    connect_args=connect_args,
    json_serializer=dumps_decimal_json,
    pool_pre_ping=True,
    pool_recycle=1800,
    pool_timeout=POOL_TIMEOUT_SECONDS,
    **_pool_kwargs,
)


def _apply_transaction_timeouts(connection) -> None:
    """Bound every PostgreSQL transaction on this engine (SET LOCAL).

    Runs on the connection that just began a transaction, in that same
    transaction, so it is safe behind a transaction pooler and never
    leaks to the next pooled client. SQLite (tests/dev) has no such
    settings and is skipped. One round trip per transaction begin.
    """
    if connection.dialect.name != "postgresql":
        return
    connection.execute(text(
        "SELECT set_config('statement_timeout', :statement_ms, true), "
        "set_config('lock_timeout', :lock_ms, true)"
    ), {"statement_ms": str(STATEMENT_TIMEOUT_MS), "lock_ms": str(LOCK_TIMEOUT_MS)})


def register_transaction_timeouts(target_engine) -> None:
    """Apply the same bounded waits to a secondary engine (owner-controls
    CLI) so no engine in the process waits unbounded."""
    event.listen(target_engine, "begin", _apply_transaction_timeouts)


register_transaction_timeouts(engine)

SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)


class Base(DeclarativeBase):
    """The single declarative base for all SQLAlchemy ORM models."""


def get_session():
    """FastAPI dependency: one transactional session per request."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
