# File: src/capitalguard/infrastructure/db/uow.py
# Version: v2.x (Original File)
# ✅ THE FIX: (Original File)
#    - 1. هذا الملف هو "وحدة العمل" (Unit of Work) الأساسية.
# 🎯 IMPACT: مطلوب بواسطة جميع المعالجات (Handlers) التي تبدأ بـ `@uow_transaction`.

import asyncio
import logging
import threading
from contextlib import contextmanager
from functools import wraps
from typing import Optional, Generator, Any, Callable

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker, Session, scoped_session
from telegram import Update
from telegram.ext import ContextTypes

from capitalguard.config import settings
from .models import Base
from .repository import UserRepository

log = logging.getLogger(__name__)


# Fixed user-facing failure text (no exception content, no claim that anyone was notified). Kept equal to
# interfaces.telegram.handler_flow.SAFE_FAILURE_TEXT (a test pins the equality); the infrastructure layer
# must not import from the interface layer.
SAFE_FAILURE_TEXT = "⚠️ تعذّر إكمال العملية بسبب خطأ غير متوقع. حاول مرة أخرى لاحقًا."


def _mark_user_notified(exc: BaseException) -> None:
    """Tell the application error handler this failure already got a user-facing reply (best effort)."""
    try:
        setattr(exc, "cg_user_notified", True)
    except Exception as attr_error:
        log.debug("Could not mark exception as notified: error_type=%s", type(attr_error).__name__)

# --- Database Engine & Session Setup ---

try:
    log.info(f"Initializing database engine for URL: ...{settings.DATABASE_URL[-20:]}")
    engine = create_engine(
        settings.DATABASE_URL,
        pool_pre_ping=True,
        pool_recycle=3600,
        connect_args={
            "keepalives": 1,
            "keepalives_idle": 30,
            "keepalives_interval": 10,
            "keepalives_count": 5,
        },
    )
    
    # Scope sessions by asyncio task when running async code. A thread-only
    # scoped_session lets concurrent Telegram/background tasks share one
    # SQLAlchemy Session and close each other's connections.
    _session_factory = sessionmaker(bind=engine, expire_on_commit=False)

    def _session_scope_key():
        try:
            task = asyncio.current_task()
        except RuntimeError:
            task = None
        return task if task is not None else threading.get_ident()

    SessionScoped = scoped_session(_session_factory, scopefunc=_session_scope_key)
    log.info("Database engine and scoped session factory initialized successfully.")

except Exception as e:
    log.critical("Failed to initialize database engine: error_type=%s", type(e).__name__)
    # This is a fatal error, the application cannot run.
    raise

def create_tables():
    """Creates all tables defined in models.py."""
    log.info("Creating database tables if they do not exist...")
    try:
        Base.metadata.create_all(engine)
        log.info("Database tables checked/created successfully.")
    except Exception as e:
        log.critical("Failed to create database tables: error_type=%s", type(e).__name__)
        raise

# --- Unit of Work (UoW) Context Manager ---

@contextmanager
def session_scope() -> Generator[Session, None, None]:
    """
    Provide a transactional scope around a series of operations.
    This handles session creation, commit, rollback, and closing.
    """
    session = SessionScoped()
    log.debug(f"Session {id(session)} opened.")
    try:
        yield session
        session.commit()
        log.debug(f"Session {id(session)} committed.")
    except Exception as e:
        log.error("Session rollback due to exception: error_type=%s", type(e).__name__)
        session.rollback()
        raise
    finally:
        SessionScoped.remove()
        log.debug(f"Session {id(session)} closed and removed.")

# --- PTB Handler Decorator ---

def uow_transaction(func: Callable[..., Any]) -> Callable[..., Any]:
    """
    Decorator for python-telegram-bot handlers to inject a clean db_session
    and handle commit/rollback automatically.
    
    It also injects the `db_user` object if `require_active_user`
    is not present (for fallback).
    """
    @wraps(func)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE, *args: Any, **kwargs: Any) -> Any:
        session = SessionScoped()
        log.debug(f"UoW Decorator: Session {id(session)} opened for handler {func.__name__}")
        
        db_user = None
        if update and update.effective_user:
            try:
                db_user = UserRepository(session).find_by_telegram_id(update.effective_user.id)
            except Exception as e:
                log.error("UoW: Failed to fetch db_user user_id=%s error_type=%s", update.effective_user.id, type(e).__name__)
                # Don't fail the handler, just pass None
        
        try:
            # Inject db_session and db_user into kwargs if not already present
            # (This allows other decorators like @require_active_user to run first
            # and provide their own db_user if needed)
            if 'db_session' not in kwargs:
                kwargs['db_session'] = session
            if 'db_user' not in kwargs:
                kwargs['db_user'] = db_user
                
            result = await func(update, context, *args, **kwargs)
            
            session.commit()
            log.debug(f"UoW Decorator: Session {id(session)} committed for handler {func.__name__}.")
            return result
        
        except Exception as e:
            # Type-only: exception text/tracebacks can carry the bot token or DB URL.
            log.error("UoW Decorator: rollback for handler %s error_type=%s", func.__name__, type(e).__name__)
            session.rollback()
            
            # Try to inform the user of the error
            try:
                await update.effective_message.reply_text(SAFE_FAILURE_TEXT)
                _mark_user_notified(e)
            except Exception as notify_e:
                log.error("Failed to notify user of handler error: error_type=%s", type(notify_e).__name__)
                
            # (Rethrow the exception so PTB's error handler can log it)
            raise
            
        finally:
            SessionScoped.remove()
            log.debug(f"UoW Decorator: Session {id(session)} closed and removed for handler {func.__name__}.")

    return wrapper