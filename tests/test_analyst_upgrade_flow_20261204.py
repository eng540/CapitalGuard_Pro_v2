import asyncio
from contextlib import contextmanager
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from capitalguard.infrastructure.db.models import AnalystUpgradeRequest, User
from capitalguard.interfaces.telegram import commands as c


@pytest.fixture()
def db(monkeypatch):
    engine = create_engine("sqlite://")
    User.__table__.create(engine)
    AnalystUpgradeRequest.__table__.create(engine)
    factory = sessionmaker(engine, expire_on_commit=False)

    @contextmanager
    def scope():
        session = factory()
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    monkeypatch.setattr("capitalguard.infrastructure.db.uow.session_scope", scope)
    monkeypatch.setattr(c.settings, "TELEGRAM_ADMIN_CHAT_ID", "999", raising=False)
    return factory


def _q(user_id, data="upgrade:request"):
    q = MagicMock()
    q.data = data
    q.answer = AsyncMock()
    q.edit_message_text = AsyncMock()
    q.message = NS(text="طلب")
    u = NS(id=user_id, first_name="M", username="m")
    return NS(callback_query=q, effective_user=u), q


def _ctx():
    ctx = MagicMock()
    ctx.bot.send_message = AsyncMock()
    return ctx


def test_texts_are_arabic_no_english_labels():
    for t in (c.UPGRADE_INFO_AR, c.UPGRADE_SENT_AR, c.UPGRADE_APPROVED_AR,
              c.UPGRADE_NO_ADMIN_AR, c.UPGRADE_WAIT_AR):
        assert "Contact support" not in t and "Become an Analyst" not in t
        assert any("\u0600" <= ch <= "\u06ff" for ch in t)


def test_request_is_durable_and_pending_blocks_duplicate(db):
    upd, q = _q(5)
    ctx = _ctx()
    asyncio.run(c.upgrade_request_callback(upd, ctx))
    assert ctx.bot.send_message.await_count == 1
    assert ctx.bot.send_message.await_args.kwargs["chat_id"] == 999
    with db() as s:
        rows = s.query(AnalystUpgradeRequest).all()
        assert len(rows) == 1 and rows[0].status == "pending"
    upd2, q2 = _q(5)
    ctx2 = _ctx()
    asyncio.run(c.upgrade_request_callback(upd2, ctx2))
    assert ctx2.bot.send_message.await_count == 0
    assert "قائماً" in q2.edit_message_text.await_args.args[0]
    with db() as s:
        assert s.query(AnalystUpgradeRequest).count() == 1


def test_request_without_admin_is_explicit_not_silent(db, monkeypatch):
    monkeypatch.setattr(c.settings, "TELEGRAM_ADMIN_CHAT_ID", None, raising=False)
    upd, q = _q(6)
    ctx = _ctx()
    asyncio.run(c.upgrade_request_callback(upd, ctx))
    assert "لم يُرسل" in q.edit_message_text.await_args.args[0]
    assert ctx.bot.send_message.await_count == 0


def test_non_admin_cannot_decide(db):
    upd, q = _q(123, data="upgrade:ok:1")
    ctx = _ctx()
    asyncio.run(c.upgrade_decision_callback(upd, ctx))
    assert q.answer.await_args.kwargs.get("show_alert") is True
    assert ctx.bot.send_message.await_count == 0


def test_admin_reject_requires_recorded_reason_and_notifies(db):
    with db() as s:
        row = AnalystUpgradeRequest(telegram_user_id=5, status="pending")
        s.add(row)
        s.commit()
        rid = row.id
    upd, q = _q(999, data=f"upgrade:no:{rid}")
    ctx = _ctx()
    asyncio.run(c.upgrade_decision_callback(upd, ctx))
    assert "سبب الرفض" in q.edit_message_text.await_args.args[0]
    upd, q = _q(999, data=f"upgrade:no:{rid}:channel")
    ctx = _ctx()
    asyncio.run(c.upgrade_decision_callback(upd, ctx))
    assert ctx.bot.send_message.await_args.kwargs["chat_id"] == 5
    assert "لا توجد قناة" in ctx.bot.send_message.await_args.kwargs["text"]
    with db() as s:
        row = s.get(AnalystUpgradeRequest, rid)
        assert row.status == "rejected" and row.decision_reason


def test_admin_approve_promotes_and_notifies(db, monkeypatch):
    with db() as s:
        s.add(User(telegram_user_id=5, user_type="TRADER", is_active=True))
        row = AnalystUpgradeRequest(telegram_user_id=5, status="pending")
        s.add(row)
        s.commit()
        rid = row.id
    async def refresh(bot, target, dispatch=None):
        await dispatch(None, None)
    monkeypatch.setattr(c.role_menu, "refresh_display", refresh)
    upd, q = _q(999, data=f"upgrade:ok:{rid}")
    ctx = _ctx()
    asyncio.run(c.upgrade_decision_callback(upd, ctx))
    with db() as s:
        assert s.query(User).filter_by(telegram_user_id=5).one().user_type.value == "ANALYST" if hasattr(s.query(User).filter_by(telegram_user_id=5).one().user_type, "value") else s.query(User).filter_by(telegram_user_id=5).one().user_type == "ANALYST"
        assert s.get(AnalystUpgradeRequest, rid).status == "approved"
    assert ctx.bot.send_message.await_args.kwargs["chat_id"] == 5
