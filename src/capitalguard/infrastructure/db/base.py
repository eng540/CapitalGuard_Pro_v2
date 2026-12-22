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

from sqlalchemy import create_engine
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
def connect_args_for(database_url: str) -> dict:
    if database_url.startswith("sqlite"):
        return {"check_same_thread": False}
    args = {
        "keepalives": 1,
        "keepalives_idle": 30,
        "keepalives_interval": 10,
        "keepalives_count": 5,
    }
    if database_url.startswith(("postgresql+psycopg://", "postgres+psycopg://")):
        args["prepare_threshold"] = None
    return args


connect_args = connect_args_for(settings.DATABASE_URL)

engine = create_engine(
    settings.DATABASE_URL,
    connect_args=connect_args,
    json_serializer=dumps_decimal_json,
    pool_pre_ping=True,
    pool_recycle=1800,
)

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
