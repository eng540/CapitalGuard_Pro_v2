"""Real-registry reproductions of nested session_scope() hazards (read-only ranking, items 1 and 2).

A nested session_scope() in the same asyncio task / thread shares the caller's registry session, COMMITS it and then
closes it (SessionScoped.remove()). These tests assert the CORRECT behaviour: the caller's unit of work stays open, its
objects stay attached, and its pending uncommitted change is not committed behind its back. Real registry, real
session_scope, real repositories on the SQLite test DB; only the notifier is a fake. Offline; not live proof."""
import types

import pytest
from sqlalchemy import inspect as sa_inspect, text

from capitalguard.application.services.audit_service import AuditService
from capitalguard.application.services.creation_service import CreationService
from capitalguard.application.services.trade_service import TradeService
from capitalguard.infrastructure.db import uow
from capitalguard.infrastructure.db.models import RecommendationEvent
from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository

from tests.test_reconcile_independent_session import _make_rec, registry  # noqa: F401

pytestmark = pytest.mark.asyncio


def _committed_first_name(db_engine, user_id):
    with db_engine.connect() as conn:  # a different connection: sees committed rows only
        return conn.execute(text("select first_name from users where id=:i"), {"i": user_id}).scalar()


def _committed_is_shadow(db_engine, rec_id):
    with db_engine.connect() as conn:
        return conn.execute(text("select is_shadow from recommendations where id=:i"), {"i": rec_id}).scalar()


def _bare(cls):
    svc = object.__new__(cls)
    sent = []

    async def send_private_text(chat_id, text):
        sent.append((chat_id, text))
    svc.notifier = types.SimpleNamespace(send_private_text=send_private_text)
    return svc, sent


@pytest.mark.parametrize("cls", [CreationService, TradeService], ids=["creation_service", "trade_service"])
async def test_notify_helper_inside_the_publish_scope_keeps_the_outer_session_open(registry, db_engine, cls):
    """background_publish_and_index awaits _notify_user_trade_update INSIDE its own session_scope."""
    svc, sent = _bare(cls)
    s0 = registry()
    rec = _make_rec(s0, 7912)
    user = UserRepository(s0).find_by_telegram_id(7912)
    uid = user.id
    registry.remove()
    with uow.session_scope() as session:
        rec_orm = RecommendationRepository().get(session, rec.id)
        rec_orm.is_shadow = True  # pending change of the outer scope
        await svc._notify_user_trade_update(user_id=uid, text="published")
        assert sent and sent[0][1] == "published"
        harm = []
        if sa_inspect(rec_orm).detached:
            harm.append("outer object detached")
        if _committed_is_shadow(db_engine, rec.id) in (True, 1):
            harm.append("pending change committed")
        if uow.SessionScoped() is not session:
            harm.append("registry session replaced")
        assert not harm, harm


@pytest.mark.parametrize("cls", [CreationService, TradeService], ids=["creation_service", "trade_service"])
async def test_notify_helper_missing_user_sends_nothing_without_error_and_keeps_outer_session(registry, db_engine, caplog, cls):
    """Missing-user guard: no send, no error-level log (a removed guard would be swallowed as an error), outer scope intact."""
    import logging
    svc, sent = _bare(cls)
    s0 = registry()
    rec = _make_rec(s0, 7915)
    registry.remove()
    caplog.set_level(logging.DEBUG)
    with uow.session_scope() as session:
        rec_orm = RecommendationRepository().get(session, rec.id)
        rec_orm.is_shadow = True
        await svc._notify_user_trade_update(user_id=987654321, text="published")
        assert sent == []
        assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
        if cls is CreationService:
            # The helper logs swallowed failures on its own logger. Keep the root ERROR check above,
            # but don't treat unrelated watchdog health warnings as notification failures.
            assert not [r for r in caplog.records if r.name == cls.__module__ and r.levelno >= logging.WARNING]
        else:
            assert [r for r in caplog.records
                    if r.name == cls.__module__ and r.levelno == logging.WARNING and "not found" in r.getMessage()]
        assert not sa_inspect(rec_orm).detached
        assert uow.SessionScoped() is session
        assert _committed_is_shadow(db_engine, rec.id) not in (True, 1)
