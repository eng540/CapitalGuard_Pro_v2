# tests/test_f20_notify_after_commit_20261206.py
"""F-20: user-trade private notifications are sent only AFTER the transaction commits.

Before the fix, each of these paths awaited the Telegram send while the
`with_for_update()` row lock was still held, and a later commit failure left
the user told about a change that had rolled back. The fixed order is:
commit first, notify after.

Every test installs a commit spy on the session and a send recorder on the
notifier, then asserts the order is COMMIT before SEND. On the old order
(notify-then-commit) every one of these tests fails.
"""
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest

from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.infrastructure.db.models import (
    User,
    UserTrade,
    UserTradeStatusEnum as UserTradeStatus,
)
from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository

pytestmark = pytest.mark.asyncio


def _service(events):
    notifier = MagicMock()
    notifier.send_private_text = AsyncMock(side_effect=lambda *a, **k: events.append("SEND"))
    return LifecycleService(repo=RecommendationRepository(), notifier=notifier)


def _spy_commit(db_session, events):
    real_commit = db_session.commit

    def spy():
        events.append("COMMIT")
        return real_commit()

    db_session.commit = spy


def _user(db_session, telegram_id=888):
    user = UserRepository(db_session).find_or_create(telegram_id=telegram_id, first_name="F20")
    user.is_active = True
    db_session.commit()
    return user


def _trade(db_session, user, status, **overrides):
    values = dict(
        user_id=user.id,
        asset="BTCUSDT",
        side="LONG",
        entry=Decimal("100"),
        stop_loss=Decimal("95"),
        targets=[{"price": "110", "close_percent": 100.0}],
        status=status,
    )
    values.update(overrides)
    trade = UserTrade(**values)
    db_session.add(trade)
    db_session.commit()
    return trade


def _assert_commit_before_send(events):
    assert events.count("SEND") == 1, f"expected exactly one send, got {events}"
    assert "COMMIT" in events, f"expected a commit, got {events}"
    assert events.index("COMMIT") < events.index("SEND"), (
        f"notification sent before the transaction committed: {events}"
    )


async def test_close_user_trade_notifies_after_commit(db_session):
    events = []
    service = _service(events)
    user = _user(db_session)
    trade = _trade(db_session, user, UserTradeStatus.ACTIVATED)
    _spy_commit(db_session, events)

    result = await service.close_user_trade_async(
        user_id=str(user.telegram_user_id), trade_id=trade.id,
        exit_price=Decimal("105"), db_session=db_session,
    )

    assert result.status == UserTradeStatus.CLOSED
    _assert_commit_before_send(events)


async def test_partial_close_user_trade_notifies_after_commit(db_session):
    events = []
    service = _service(events)
    user = _user(db_session)
    trade = _trade(db_session, user, UserTradeStatus.ACTIVATED, open_size_percent=Decimal("100"))
    _spy_commit(db_session, events)

    result = await service.partial_close_user_trade_async(
        user_id=str(user.telegram_user_id), trade_id=trade.id,
        close_percent=Decimal("50"), exit_price=Decimal("105"), db_session=db_session,
    )

    assert result.open_size_percent == Decimal("50")
    _assert_commit_before_send(events)


async def test_breakeven_move_notifies_after_commit(db_session):
    events = []
    service = _service(events)
    user = _user(db_session)
    trade = _trade(db_session, user, UserTradeStatus.ACTIVATED)
    pre_asset = service.user_trade_be_identity(db_session, UserTrade.id == trade.id, UserTrade.user_id == user.id)
    _spy_commit(db_session, events)

    result = await service.move_user_trade_stop_to_breakeven_async(
        user_id=str(user.telegram_user_id), trade_id=trade.id, db_session=db_session,
        be_price_snapshot=(pre_asset, Decimal("101")),
    )

    assert result.stop_loss == Decimal("100")
    _assert_commit_before_send(events)


async def test_pending_entry_update_notifies_after_commit(db_session):
    events = []
    service = _service(events)
    user = _user(db_session)
    trade = _trade(db_session, user, UserTradeStatus.WATCHLIST)
    _spy_commit(db_session, events)

    result = await service.update_pending_user_trade_entry_async(
        user_id=str(user.telegram_user_id), trade_id=trade.id,
        new_entry=Decimal("99"), db_session=db_session,
    )

    assert result.entry == Decimal("99")
    _assert_commit_before_send(events)


async def test_cancel_pending_notifies_after_commit(db_session):
    events = []
    service = _service(events)
    user = _user(db_session)
    trade = _trade(db_session, user, UserTradeStatus.PENDING_ACTIVATION)
    _spy_commit(db_session, events)

    result = await service.cancel_pending_user_trade_async(
        user_id=str(user.telegram_user_id), trade_id=trade.id, db_session=db_session,
    )

    assert result.status == UserTradeStatus.CANCELLED
    _assert_commit_before_send(events)


async def test_explicit_activation_notifies_after_commit(db_session):
    events = []
    service = _service(events)
    user = _user(db_session)
    trade = _trade(db_session, user, UserTradeStatus.PENDING_ACTIVATION)
    _spy_commit(db_session, events)

    result = await service.activate_pending_user_trade_async(
        user_id=str(user.telegram_user_id), trade_id=trade.id,
        activation_price=Decimal("100"), db_session=db_session,
    )

    assert result.status == UserTradeStatus.ACTIVATED
    _assert_commit_before_send(events)


async def test_failed_commit_sends_no_notification(db_session):
    """A commit failure must leave the user untold: no SEND at all (the old
    order sent first and rolled back afterwards)."""
    events = []
    service = _service(events)
    user = _user(db_session)
    trade = _trade(db_session, user, UserTradeStatus.ACTIVATED)

    def failing_commit():
        events.append("COMMIT")
        raise RuntimeError("simulated commit failure")

    db_session.commit = failing_commit

    with pytest.raises(RuntimeError):
        await service.close_user_trade_async(
            user_id=str(user.telegram_user_id), trade_id=trade.id,
            exit_price=Decimal("105"), db_session=db_session,
        )

    assert "SEND" not in events, f"notification escaped a rolled-back transaction: {events}"


# --- Post-commit session validity (Waffar review question on PR #473) ---

from capitalguard.infrastructure.db import uow  # noqa: E402
from sqlalchemy import inspect as sa_inspect  # noqa: E402

from tests.test_reconcile_independent_session import registry  # noqa: E402,F401


def test_session_factory_does_not_expire_on_commit():
    # uow.py builds the scoped factory with expire_on_commit=False, so a commit
    # never expires loaded attributes; _commit_and_dispatch then re-reads the row
    # with session.refresh() while the session is still open.
    assert uow._session_factory.kw.get("expire_on_commit") is False


def test_trade_attributes_readable_after_commit_within_scope(registry):  # noqa: F811
    """The exact state _notify_trade_event runs in: after commit, inside the scope.

    The session must be open and the ORM object bound; attribute reads (what the
    notification text builder does) must work, including a forced lazy reload,
    which would raise DetachedInstanceError on a closed session.
    """
    with uow.session_scope() as s:
        user = UserRepository(s).find_or_create(telegram_id=4212, first_name="F20X")
        s.flush()
        trade = UserTrade(
            user_id=user.id,
            asset="BTCUSDT",
            side="LONG",
            entry=Decimal("100"),
            stop_loss=Decimal("95"),
            targets=[{"price": "110", "close_percent": 100.0}],
            status=UserTradeStatus.ACTIVATED,
        )
        s.add(trade)
        s.commit()
        state = sa_inspect(trade)
        assert trade in s and s.is_active
        assert not state.detached and not state.expired
        assert trade.asset == "BTCUSDT" and float(trade.entry) == 100.0
        s.expire(trade)  # force the lazy path
        assert trade.asset == "BTCUSDT"
        assert float(trade.stop_loss) == 95.0
