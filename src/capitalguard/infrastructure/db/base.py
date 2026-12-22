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

# Connection arguments: the union of the three former engines.
# - SQLite: check_same_thread=False (tests/dev share connections across threads).
# - PostgreSQL: prepare_threshold=None disables psycopg server-side prepared
#   statements, which transaction poolers (PgBouncer/Supabase) reject with
#   DuplicatePreparedStatement; TCP keepalives keep idle pooled connections
#   from being dropped silently by the network.
if settings.DATABASE_URL.startswith("sqlite"):
    connect_args = {"check_same_thread": False}
else:
    connect_args = {
        "prepare_threshold": None,
        "keepalives": 1,
        "keepalives_idle": 30,
        "keepalives_interval": 10,
        "keepalives_count": 5,
    }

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
