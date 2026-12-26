# alembic/env.py (Updated for v3.0)

import os
from logging.config import fileConfig

from sqlalchemy import engine_from_config
from sqlalchemy import pool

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

def run_migrations_online() -> None:
    connectable = engine_from_config(
        config.get_section(config.config_ini_section),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    with connectable.connect() as connection:
        context.configure(
            connection=connection, target_metadata=target_metadata
        )
        with context.begin_transaction():
            context.run_migrations()

if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()