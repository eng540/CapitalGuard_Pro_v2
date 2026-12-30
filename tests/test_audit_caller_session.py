"""Real-registry tests for AuditService events reads with the handler's own session (hazard B, ranking item 2).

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


async def test_audit_events_does_not_commit_or_close_the_handlers_session(registry, db_engine):
    s = registry()
    rec = _make_rec(s, 7911)
    user = UserRepository(s).find_by_telegram_id(7911)
    user.first_name = "PENDING-NOT-COMMITTED"  # uncommitted change of the handler's unit of work
    svc = AuditService(RecommendationRepository(), UserRepository)
    s.add(RecommendationEvent(recommendation_id=rec.id, event_type="CREATED_PENDING", event_data={}))
    s.flush()
    events = svc.get_recommendation_events_for_user(rec.id, "7911", session=s)
    assert [e["type"] for e in events] == ["CREATED_PENDING"]
    harm = []
    if sa_inspect(user).detached:
        harm.append("user detached")
    if _committed_first_name(db_engine, user.id) == "PENDING-NOT-COMMITTED":
        harm.append("pending change committed")
    if uow.SessionScoped() is not s:
        harm.append("registry session replaced")
    s.rollback()  # release the SQLite write lock held by the uncommitted change before teardown
    assert not harm, harm


async def test_audit_trade_events_error_path_keeps_the_handlers_session(registry, db_engine):
    s = registry()
    _make_rec(s, 7913)
    user = UserRepository(s).find_by_telegram_id(7913)
    user.first_name = "PENDING-NOT-COMMITTED"
    s.flush()
    svc = AuditService(RecommendationRepository(), UserRepository)
    with pytest.raises(ValueError):
        svc.get_user_trade_events_for_user(999999, "7913", session=s)
    harm = []
    if sa_inspect(user).detached:
        harm.append("user detached")
    if uow.SessionScoped() is not s:
        harm.append("registry session replaced")
    if _committed_first_name(db_engine, user.id) == "PENDING-NOT-COMMITTED":
        harm.append("pending change committed")
    s.rollback()
    assert not harm, harm


async def test_audit_without_session_argument_still_works_standalone(registry):
    """Negative control: existing callers that pass no session keep the old standalone behaviour."""
    s = registry()
    rec = _make_rec(s, 7914)
    s.add(RecommendationEvent(recommendation_id=rec.id, event_type="CREATED_PENDING", event_data={}))
    s.commit()
    registry.remove()
    svc = AuditService(RecommendationRepository(), UserRepository)
    assert [e["type"] for e in svc.get_recommendation_events_for_user(rec.id, "7914")] == ["CREATED_PENDING"]
    with pytest.raises(ValueError):
        svc.get_user_trade_events_for_user(999999, "7914")


@pytest.mark.parametrize("analyst, method", [(True, "get_recommendation_events_for_user"), (False, "get_user_trade_events_for_user")])
async def test_events_cmd_passes_the_handlers_db_session_to_audit(monkeypatch, analyst, method):
    from capitalguard.interfaces.telegram import commands as c
    seen = {}

    class _Audit:
        def get_recommendation_events_for_user(self, rid, uid, session=None, *, is_admin=False):
            seen["m"], seen["session"], seen["is_admin"] = "get_recommendation_events_for_user", session, is_admin
            return []

        def get_user_trade_events_for_user(self, rid, uid, session=None, *, is_admin=False):
            seen["m"], seen["session"], seen["is_admin"] = "get_user_trade_events_for_user", session, is_admin
            return []

    class _Msg:
        async def reply_html(self, *a, **k):
            pass

    monkeypatch.setattr(c, "get_service", lambda *a, **k: _Audit())
    marker = object()
    monkeypatch.setattr(c, "_resolve_events_target", lambda session, user, raw: int(raw))   # resolution is covered by its own tests
    user = types.SimpleNamespace(user_type=c.UserType.ANALYST if analyst else c.UserType.TRADER, telegram_user_id=1, id=1)
    await __import__("inspect").unwrap(c.events_cmd)(types.SimpleNamespace(message=_Msg()), types.SimpleNamespace(args=["5"]), db_session=marker, db_user=user)
    assert seen == {"m": method, "session": marker, "is_admin": False}


# ---- ownership (negative) tests: the caller-session path must keep both owner checks ----
async def test_rec_events_denied_for_a_non_owner_and_never_leak_events(registry):
    s = registry()
    rec = _make_rec(s, 7921)
    s.add(RecommendationEvent(recommendation_id=rec.id, event_type="CREATED_PENDING", event_data={"k": "v"}))
    s.commit()
    UserRepository(s).find_or_create(telegram_id=7922, first_name="Other")
    s.commit()
    svc = AuditService(RecommendationRepository(), UserRepository)
    assert [e["type"] for e in svc.get_recommendation_events_for_user(rec.id, "7921", session=s)] == ["CREATED_PENDING"]
    with pytest.raises(ValueError) as ei:
        svc.get_recommendation_events_for_user(rec.id, "7922", session=s)
    assert str(ei.value) == "Access denied. You do not own this recommendation."
    assert uow.SessionScoped() is s


async def test_trade_events_only_for_the_trade_owner(registry):
    from decimal import Decimal
    from capitalguard.infrastructure.db.models import UserTrade, UserTradeEvent
    from capitalguard.domain.entities import UserTradeStatus
    s = registry()
    owner = UserRepository(s).find_or_create(telegram_id=7931, first_name="Owner")
    other = UserRepository(s).find_or_create(telegram_id=7932, first_name="Other")
    t = UserTrade(user_id=owner.id, asset="BTCUSDT", side="LONG", entry=Decimal("100"), stop_loss=Decimal("90"),
                  targets=[{"price": "200", "close_percent": 100}], status=UserTradeStatus.ACTIVATED)
    s.add(t)
    s.commit()
    s.add(UserTradeEvent(user_trade_id=t.id, event_type="ACTIVATED", event_data={"k": "v"}))
    s.commit()
    svc = AuditService(RecommendationRepository(), UserRepository)
    assert [e["type"] for e in svc.get_user_trade_events_for_user(t.id, "7931", session=s)] == ["ACTIVATED"]
    with pytest.raises(ValueError) as ei:
        svc.get_user_trade_events_for_user(t.id, "7932", session=s)
    assert str(ei.value) == f"UserTrade #{t.id} not found."
    assert uow.SessionScoped() is s


@pytest.mark.parametrize("method", ["get_recommendation_events_for_user", "get_user_trade_events_for_user"])
async def test_unknown_user_is_refused_before_any_lookup_for_both_reads(registry, method):
    """User-not-found guard: an unknown telegram id gets exactly the service message, with the caller session left intact."""
    s = registry()
    rec = _make_rec(s, 7941)
    svc = AuditService(RecommendationRepository(), UserRepository)
    with pytest.raises(ValueError) as ei:
        getattr(svc, method)(rec.id, "999000111", session=s)
    assert str(ei.value) == "User not found."
    assert uow.SessionScoped() is s
