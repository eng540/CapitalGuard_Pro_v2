# tests/test_f20_engine_paths_notify_after_commit_20261206.py
"""F-20 (engine paths): user-trade event handlers notify only after the commit.

The four alert-engine handlers ran `await notifier.send...` while the
`with_for_update()` row lock was held, and before the commit. The fix keeps
the same texts and outcomes but commits first and notifies after, so the lock
never extends over network I/O and a rolled-back change is never announced.

These tests use the real task-scoped registry and real commits on the test DB
(the `registry` fixture), and spy on the session the handler itself opens.
On the old order every test here fails.
"""
import contextlib
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest

from capitalguard.application.services import lifecycle_service as lc_mod
from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.infrastructure.db import uow
from capitalguard.infrastructure.db.models import (
    UserTrade,
    UserTradeEvent,
    UserTradeStatusEnum as UserTradeStatus,
)
from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository

from tests.test_reconcile_independent_session import registry  # noqa: F401  (real registry fixture + DB cleanup)

pytestmark = pytest.mark.asyncio

D = Decimal


def _service(events):
    notifier = MagicMock()

    def _record(*a, **k):
        text = a[1] if len(a) > 1 else k.get("text", "")
        title = str(text).splitlines()[0] if text else ""
        events.append(f"SEND|{title}")

    notifier.send_private_text = AsyncMock(side_effect=_record)
    return LifecycleService(repo=RecommendationRepository(), notifier=notifier)


@contextlib.contextmanager
def _spy_scope(events):
    with uow.session_scope() as s:
        real_commit = s.commit

        def spy():
            events.append("COMMIT")
            return real_commit()

        s.commit = spy
        yield s


def _install_spy(monkeypatch, events):
    monkeypatch.setattr(lc_mod, "session_scope", lambda: _spy_scope(events))


def _make_trade(user, status, **overrides):
    values = dict(
        user_id=user.id,
        asset="BTCUSDT",
        side="LONG",
        entry=D("100"),
        stop_loss=D("90"),
        targets=[{"price": "110", "close_percent": 50.0}, {"price": "120", "close_percent": 50.0}],
        status=status,
        open_size_percent=D("100"),
    )
    values.update(overrides)
    return UserTrade(**values)


def _setup(registry, monkeypatch, status, **overrides):
    """Real commit through the real scoped session so the handler's own session sees the row."""
    events = []
    _install_spy(monkeypatch, events)
    service = _service(events)
    with uow.session_scope() as s:
        user = UserRepository(s).find_or_create(telegram_id=4206, first_name="F20E")
        trade = _make_trade(user, status, **overrides)
        s.add(trade)
        s.commit()
        trade_id = trade.id
    return service, events, trade_id


def _assert_commit_before_any_send(events, min_sends=1):
    sends = sum(1 for e in events if str(e).startswith("SEND"))
    assert sends >= min_sends, f"expected at least {min_sends} send(s), got {events}"
    assert "COMMIT" in events, f"expected a commit, got {events}"
    first_send = next(i for i, e in enumerate(events) if str(e).startswith("SEND"))
    assert events.index("COMMIT") < first_send, (
        f"notification sent before the transaction committed: {events}"
    )


async def test_activation_event_notifies_after_commit(registry, monkeypatch):
    service, events, trade_id = _setup(registry, monkeypatch, UserTradeStatus.PENDING_ACTIVATION)

    await service.process_user_trade_activation_event(trade_id)

    with uow.session_scope() as s:
        assert s.get(UserTrade, trade_id).status == UserTradeStatus.ACTIVATED
    _assert_commit_before_any_send(events)


async def test_invalidation_event_notifies_after_commit(registry, monkeypatch):
    service, events, trade_id = _setup(registry, monkeypatch, UserTradeStatus.WATCHLIST)

    await service.process_user_trade_invalidation_event(trade_id, D("95"))

    with uow.session_scope() as s:
        assert s.get(UserTrade, trade_id).status == UserTradeStatus.CLOSED
    _assert_commit_before_any_send(events)


async def test_sl_hit_event_notifies_after_commit(registry, monkeypatch):
    service, events, trade_id = _setup(registry, monkeypatch, UserTradeStatus.ACTIVATED)

    await service.process_user_trade_sl_hit_event(trade_id, D("90"))

    with uow.session_scope() as s:
        assert s.get(UserTrade, trade_id).status == UserTradeStatus.CLOSED
    _assert_commit_before_any_send(events)


async def test_tp_hit_intermediate_notifies_after_commit(registry, monkeypatch):
    service, events, trade_id = _setup(registry, monkeypatch, UserTradeStatus.ACTIVATED)

    await service.process_user_trade_tp_hit_event(trade_id, 1, D("110"))

    with uow.session_scope() as s:
        trade = s.get(UserTrade, trade_id)
        assert trade.status == UserTradeStatus.ACTIVATED
        assert any(e.event_type == "TP1_HIT" for e in trade.events)
    _assert_commit_before_any_send(events)


async def test_tp_hit_final_both_notices_after_commit(registry, monkeypatch):
    service, events, trade_id = _setup(registry, monkeypatch, UserTradeStatus.ACTIVATED)

    await service.process_user_trade_tp_hit_event(trade_id, 1, D("110"))
    events.clear()
    await service.process_user_trade_tp_hit_event(trade_id, 2, D("120"))

    with uow.session_scope() as s:
        assert s.get(UserTrade, trade_id).status == UserTradeStatus.CLOSED
    # Exact pin (outputs-C compound final target): the commit precedes the
    # first send, and the compound TP2+final event sends exactly ONE
    # notice, the final-target one; the TP2 notice is superseded
    # unpublished. A second notice or a send before the commit fails
    # this. (A trailing COMMIT is the scope's own exit commit.)
    sends = [e.split("|", 1)[1] for e in events if str(e).startswith("SEND|")]
    assert sends == ["🏆 تحقق الهدف الأخير"], events
    _assert_commit_before_any_send(events, min_sends=1)


from sqlalchemy import inspect as sa_inspect  # noqa: E402


def test_session_factory_does_not_expire_on_commit():
    # uow.py builds the scoped factory with expire_on_commit=False, so a commit
    # never expires loaded attributes; _commit_and_dispatch then re-reads the row
    # via session.refresh() while the session is still open.
    assert uow._session_factory.kw.get("expire_on_commit") is False


def test_trade_attributes_readable_after_commit_within_scope(registry):  # noqa: F811
    """The exact state _notify_trade_event runs in: after commit, inside the scope.

    The session must be open and the ORM object bound; attribute reads (what the
    notification text builder does) must work, including a forced lazy reload,
    which would raise DetachedInstanceError on a closed session.
    """
    with uow.session_scope() as s:
        user = UserRepository(s).find_or_create(telegram_id=4213, first_name="F20Y")
        s.flush()
        trade = UserTrade(
            user_id=user.id,
            asset="BTCUSDT",
            side="LONG",
            entry=D("100"),
            stop_loss=D("90"),
            targets=[{"price": "110", "close_percent": 50.0}, {"price": "120", "close_percent": 50.0}],
            status=UserTradeStatus.ACTIVATED,
            open_size_percent=D("100"),
        )
        s.add(trade)
        s.commit()
        state = sa_inspect(trade)
        assert trade in s and s.is_active
        assert not state.detached and not state.expired
        assert trade.asset == "BTCUSDT" and float(trade.entry) == 100.0
        s.expire(trade)  # force the lazy path
        assert trade.asset == "BTCUSDT"
        assert float(trade.stop_loss) == 90.0
