# src/capitalguard/infrastructure/db/models/base.py
"""Model base re-exports (CG-A06): the engine, ``Base`` and session factory
live once in ``capitalguard.infrastructure.db.base``; this module keeps the
historical import path for every model and adds only the cross-dialect JSON
type. It creates no engine or metadata registry of its own.
"""

from sqlalchemy import JSON
from sqlalchemy.dialects.postgresql import JSONB

from ..base import Base, SessionLocal, engine, get_session

# JSON on SQLite, JSONB on PostgreSQL. This keeps local integration tests portable.
JSON_TYPE = JSON().with_variant(JSONB(), "postgresql")

__all__ = ["Base", "JSON_TYPE", "SessionLocal", "engine", "get_session"]
