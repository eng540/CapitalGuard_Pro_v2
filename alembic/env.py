# alembic/env.py (Updated for v3.0)

import os
from logging.config import fileConfig

from sqlalchemy import engine_from_config
from sqlalchemy import pool
from sqlalchemy import text

from alembic import context

# This import is the key: it executes the __init__.py in the models package,
# which in turn imports all individual model files, making them known to Base.metadata.
from capitalguard.infrastructure.db import models
from capitalguard.infrastructure.db.models.base import Base

config = context.config

if config.config_file_name is not None:
    # disable_existing_loggers=False: fileConfig defaults to disabling
    # every logger created before it runs.  In-process migrations
    # (tests, embedded upgrades) would otherwise silently silence the
    # application's loggers for the rest of the process (CI 2026-12-26:
    # entitlement shadow-check warnings vanished after an Alembic
    # upgrade in the same pytest process).
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = Base.metadata

db_url = (os.getenv("DATABASE_URL") or "").strip()
if db_url.startswith("postgres://"):
    db_url = db_url.replace("postgres://", "postgresql+psycopg://", 1)
if db_url:
    # ConfigParser interpolation treats "%" specially; escape so percent-encoded passwords/socket paths survive unchanged.
    config.set_section_option(config.config_ini_section, "sqlalchemy.url", db_url.replace("%", "%%"))

def run_migrations_offline() -> None:
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()

def _connect_args(url: str) -> dict:
    """The application engine's bounded connection waits
    (infrastructure/db/base.py), mirrored here because importing
    that module would instantiate the app engine inside the
    migration process.  Without them this entrypoint step -- run
    synchronously before the supervisor on every boot -- could wait
    unbounded on a dead or saturated database endpoint while every
    other boot path fails in seconds (2027-01-01 boot incident).
    The lock/statement waits themselves are bounded declared in
    run_migrations_online below, not left to the database
    provider's silent defaults."""
    if url.startswith("sqlite"):
        return {"check_same_thread": False}
    args = {
        "connect_timeout": 5,
        "keepalives": 1,
        "keepalives_idle": 10,
        "keepalives_interval": 5,
        "keepalives_count": 3,
    }
    if url.startswith("postgresql+psycopg"):
        # Transaction poolers reject server-side prepared statements.
        args["prepare_threshold"] = None
    return args


def _timeout_seconds(name: str, default: int) -> int:
    try:
        return max(1, int(os.environ.get(name, "") or default))
    except ValueError:
        return default


def run_migrations_online() -> None:
    # Declared bounds (2027-01-01 deploy #0ac2c7dc crash loop):
    # a migration blocked behind the still-live old deployment's
    # lock fails named in lock_timeout seconds, retries a bounded
    # number of times with backoff (migration_retry), and only
    # then fails the boot -- never an unbounded/silent wait, and
    # never the provider's undeclared statement_timeout default
    # (the ~minutes QueryCanceled that alternated with
    # LockNotAvailable in that deploy's log).  statement_timeout
    # stays generous because legitimate DDL (concurrent index
    # builds) may run long; it bounds the waits lock_timeout
    # cannot (CREATE INDEX CONCURRENTLY snapshot waits).
    lock_timeout = _timeout_seconds(
        "CG_MIGRATION_LOCK_TIMEOUT_SECONDS", 10)
    statement_timeout = _timeout_seconds(
        "CG_MIGRATION_STATEMENT_TIMEOUT_SECONDS", 240)
    connectable = engine_from_config(
        config.get_section(config.config_ini_section),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
        connect_args=_connect_args(
            db_url or config.get_main_option("sqlalchemy.url") or ""),
    )

    def _attempt() -> None:
        # Fresh connection per attempt: the failed attempt's
        # transaction (and its SET LOCAL bounds) rolled back with
        # its connection, so a retry never inherits a poisoned
        # session.
        with connectable.connect() as connection:
            context.configure(
                connection=connection,
                target_metadata=target_metadata)
            with context.begin_transaction():
                if connection.dialect.name == "postgresql":
                    # SESSION level, not SET LOCAL: SET LOCAL dies
                    # at the first commit inside the run, and
                    # autocommit_block concurrent-index builds are
                    # exactly such commits -- the index phase then
                    # ran under the provider's undeclared defaults
                    # (reviewer 20793 blocker 1).  Session level
                    # survives every commit in the run.  It cannot
                    # leak to a pooled client: this engine is
                    # NullPool, the connection is dedicated to this
                    # attempt and closed with it, and both settings
                    # are RESET below after a successful run.
                    connection.execute(text(
                        "SELECT set_config('lock_timeout', "
                        ":lock_ms, false), "
                        "set_config('statement_timeout', "
                        ":statement_ms, false)"),
                        {"lock_ms": str(lock_timeout * 1000),
                         "statement_ms": str(
                             statement_timeout * 1000)})
                context.run_migrations()
                if connection.dialect.name == "postgresql":
                    # Safe restore: the declared bounds governed
                    # the migration run only; the session returns
                    # to server defaults before it is closed.
                    connection.execute(text(
                        "RESET lock_timeout"))
                    connection.execute(text(
                        "RESET statement_timeout"))

    from capitalguard.infrastructure.db.migration_retry import (
        run_migration_with_lock_retry)
    run_migration_with_lock_retry(_attempt)

if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()