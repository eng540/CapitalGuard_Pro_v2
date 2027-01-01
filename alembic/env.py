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
    No statement timeout: legitimate DDL may run long; the lock
    wait below is the bounded part."""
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


def run_migrations_online() -> None:
    connectable = engine_from_config(
        config.get_section(config.config_ini_section),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
        connect_args=_connect_args(
            db_url or config.get_main_option("sqlalchemy.url") or ""),
    )
    with connectable.connect() as connection:
        context.configure(
            connection=connection, target_metadata=target_metadata
        )
        with context.begin_transaction():
            if connection.dialect.name == "postgresql":
                # A migration blocked behind another session's lock
                # fails named in 10s instead of holding the whole
                # boot hostage; SET LOCAL never leaks to a pooled
                # client.
                connection.execute(
                    text("SET LOCAL lock_timeout = '10s'"))
            context.run_migrations()

if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()