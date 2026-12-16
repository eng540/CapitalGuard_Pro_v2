from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from capitalguard.application.services.web_command_service import WebCommandError, WebCommandService
from capitalguard.domain.entities import UserType
from capitalguard.infrastructure.db.models import UserTrade, UserTradeStatus
from capitalguard.infrastructure.db.repository import UserRepository


pytestmark = pytest.mark.asyncio


def _trade(db_session, telegram_id: int, public_ref: str, status=UserTradeStatus.ACTIVATED):
    user = UserRepository(db_session).find_or_create(telegram_id=telegram_id, first_name="Command")
    user.is_active = True
    trade = UserTrade(
        user_id=user.id,
        public_ref=public_ref,
        asset="BTCUSDT",
        side="LONG",
        entry=Decimal("100"),
        stop_loss=Decimal("95"),
        targets=[],
        status=status,
    )
    db_session.add(trade)
    db_session.commit()
    return trade


def _lifecycle(trade):
    async def close(_telegram_id, _trade_id, price, _session):
        trade.status = UserTradeStatus.CLOSED
        trade.close_price = price
        return trade

    async def cancel(_telegram_id, _trade_id, _session):
        trade.status = UserTradeStatus.CANCELLED
        trade.close_price = None
        trade.pnl_percentage = None
        return trade

    async def partial(_telegram_id, _trade_id, close_percent, _price, _session):
        trade.open_size_percent = Decimal(str(trade.open_size_percent)) - close_percent
        return trade

    async def breakeven(_telegram_id, _trade_id, _session, **_kw):
        trade.stop_loss = trade.entry
        return trade

    async def update_entry(_telegram_id, _trade_id, entry, _session):
        trade.entry = entry
        return trade

    return SimpleNamespace(
        close_user_trade_async=AsyncMock(side_effect=close),
        cancel_pending_user_trade_async=AsyncMock(side_effect=cancel),
        partial_close_user_trade_async=AsyncMock(side_effect=partial),
        move_user_trade_stop_to_breakeven_async=AsyncMock(side_effect=breakeven),
        update_pending_user_trade_entry_async=AsyncMock(side_effect=update_entry),
    )


async def test_close_command_replays_same_key_without_second_market_price(db_session):
    trade = _trade(db_session, 83001, "USR-083001/T-0001")
    lifecycle = _lifecycle(trade)
    prices = SimpleNamespace(get_cached_price=AsyncMock(return_value=110.0))
    service = WebCommandService()

    first = await service.close_user_trade(db_session, actor_telegram_id=83001, public_ref=trade.public_ref, idempotency_key="close-once", lifecycle_service=lifecycle, price_service=prices)
    replay = await service.close_user_trade(db_session, actor_telegram_id=83001, public_ref=trade.public_ref, idempotency_key="close-once", lifecycle_service=lifecycle, price_service=prices)

    assert first["replayed"] is False
    assert replay == first
    assert lifecycle.close_user_trade_async.await_count == 1
    assert prices.get_cached_price.await_count == 1
    assert set(first) == {"ok", "entity_type", "public_ref", "status", "close_price", "replayed"}
    assert first["entity_type"] == "USER_TRADE"
    assert first["public_ref"] == trade.public_ref
    assert first["status"] == UserTradeStatus.CLOSED.value


async def test_close_command_rejects_key_reuse_for_different_target(db_session):
    first_trade = _trade(db_session, 83002, "USR-083002/T-0001")
    second_trade = _trade(db_session, 83002, "USR-083002/T-0002")
    lifecycle = _lifecycle(first_trade)
    prices = SimpleNamespace(get_cached_price=AsyncMock(return_value=110.0))
    service = WebCommandService()

    await service.close_user_trade(db_session, actor_telegram_id=83002, public_ref=first_trade.public_ref, idempotency_key="shared-key", lifecycle_service=lifecycle, price_service=prices)
    with pytest.raises(WebCommandError, match="Idempotency key cannot be reused"):
        await service.close_user_trade(db_session, actor_telegram_id=83002, public_ref=second_trade.public_ref, idempotency_key="shared-key", lifecycle_service=lifecycle, price_service=prices)


async def test_close_command_rejects_foreign_or_closed_trade_before_price_lookup(db_session):
    foreign = _trade(db_session, 83003, "USR-083003/T-0001")
    own_closed = _trade(db_session, 83004, "USR-083004/T-0001", UserTradeStatus.CLOSED)
    lifecycle = _lifecycle(foreign)
    prices = SimpleNamespace(get_cached_price=AsyncMock(return_value=110.0))
    service = WebCommandService()

    with pytest.raises(WebCommandError, match="was not found"):
        await service.close_user_trade(db_session, actor_telegram_id=83004, public_ref=foreign.public_ref, idempotency_key="foreign-key", lifecycle_service=lifecycle, price_service=prices)
    with pytest.raises(WebCommandError, match="already closed"):
        await service.close_user_trade(db_session, actor_telegram_id=83004, public_ref=own_closed.public_ref, idempotency_key="closed-key", lifecycle_service=lifecycle, price_service=prices)
    assert prices.get_cached_price.await_count == 0


async def test_close_command_leaves_trade_unchanged_when_price_is_unavailable(db_session):
    trade = _trade(db_session, 83005, "USR-083005/T-0001")
    lifecycle = _lifecycle(trade)
    prices = SimpleNamespace(get_cached_price=AsyncMock(return_value=None))

    with pytest.raises(WebCommandError, match="Trusted market price is unavailable"):
        await WebCommandService().close_user_trade(db_session, actor_telegram_id=83005, public_ref=trade.public_ref, idempotency_key="no-price-key", lifecycle_service=lifecycle, price_service=prices)
    assert trade.status == UserTradeStatus.ACTIVATED
    assert lifecycle.close_user_trade_async.await_count == 0


async def test_close_command_rejects_pending_trade_before_market_price_lookup(db_session):
    trade = _trade(db_session, 83006, "USR-083006/T-0001", UserTradeStatus.WATCHLIST)
    lifecycle = _lifecycle(trade)
    prices = SimpleNamespace(get_cached_price=AsyncMock(return_value=110.0))

    with pytest.raises(WebCommandError, match="must be cancelled"):
        await WebCommandService().close_user_trade(
            db_session,
            actor_telegram_id=83006,
            public_ref=trade.public_ref,
            idempotency_key="pending-close-key",
            lifecycle_service=lifecycle,
            price_service=prices,
        )
    assert prices.get_cached_price.await_count == 0
    assert lifecycle.close_user_trade_async.await_count == 0
    assert trade.status == UserTradeStatus.WATCHLIST


async def test_cancel_pending_command_replays_without_price_or_pnl(db_session):
    trade = _trade(db_session, 83007, "USR-083007/T-0001", UserTradeStatus.PENDING_ACTIVATION)
    lifecycle = _lifecycle(trade)
    service = WebCommandService()

    first = await service.cancel_pending_user_trade(
        db_session,
        actor_telegram_id=83007,
        public_ref=trade.public_ref,
        idempotency_key="cancel-once",
        lifecycle_service=lifecycle,
    )
    replay = await service.cancel_pending_user_trade(
        db_session,
        actor_telegram_id=83007,
        public_ref=trade.public_ref,
        idempotency_key="cancel-once",
        lifecycle_service=lifecycle,
    )

    assert first["status"] == UserTradeStatus.CANCELLED.value
    assert first["close_price"] is None
    assert first["pnl_percentage"] is None
    assert replay == first
    assert lifecycle.cancel_pending_user_trade_async.await_count == 1


async def test_partial_close_command_replays_without_second_price_lookup(db_session):
    trade = _trade(db_session, 83008, "USR-083008/T-0001")
    trade.open_size_percent = Decimal("100")
    db_session.commit()
    lifecycle = _lifecycle(trade)
    prices = SimpleNamespace(get_cached_price=AsyncMock(return_value=110.0))
    service = WebCommandService()

    first = await service.partial_close_user_trade(
        db_session,
        actor_telegram_id=83008,
        public_ref=trade.public_ref,
        close_percent=Decimal("25"),
        idempotency_key="partial-once",
        lifecycle_service=lifecycle,
        price_service=prices,
    )
    replay = await service.partial_close_user_trade(
        db_session,
        actor_telegram_id=83008,
        public_ref=trade.public_ref,
        close_percent=Decimal("25"),
        idempotency_key="partial-once",
        lifecycle_service=lifecycle,
        price_service=prices,
    )

    assert first == replay
    assert first == {
        "ok": True,
        "entity_type": "USER_TRADE",
        "public_ref": trade.public_ref,
        "status": UserTradeStatus.ACTIVATED.value,
        "closed_percent": 25.0,
        "remaining_open_size_percent": 75.0,
        "partial_close_price": 110.0,
        "replayed": False,
    }
    assert lifecycle.partial_close_user_trade_async.await_count == 1
    assert prices.get_cached_price.await_count == 1


async def test_partial_close_command_rejects_pending_or_full_amount_before_price_lookup(db_session):
    pending = _trade(db_session, 83009, "USR-083009/T-0001", UserTradeStatus.WATCHLIST)
    active = _trade(db_session, 83009, "USR-083009/T-0002")
    active.open_size_percent = Decimal("40")
    db_session.commit()
    lifecycle = _lifecycle(active)
    prices = SimpleNamespace(get_cached_price=AsyncMock(return_value=110.0))
    service = WebCommandService()

    with pytest.raises(WebCommandError, match="Only an activated"):
        await service.partial_close_user_trade(
            db_session, actor_telegram_id=83009, public_ref=pending.public_ref,
            close_percent=Decimal("25"), idempotency_key="partial-pending",
            lifecycle_service=lifecycle, price_service=prices,
        )
    with pytest.raises(WebCommandError, match="less than the remaining"):
        await service.partial_close_user_trade(
            db_session, actor_telegram_id=83009, public_ref=active.public_ref,
            close_percent=Decimal("40"), idempotency_key="partial-full",
            lifecycle_service=lifecycle, price_service=prices,
        )
    assert prices.get_cached_price.await_count == 0
    assert lifecycle.partial_close_user_trade_async.await_count == 0


async def test_partial_close_command_rejects_key_reuse_with_different_percentage(db_session):
    trade = _trade(db_session, 83010, "USR-083010/T-0001")
    trade.open_size_percent = Decimal("100")
    db_session.commit()
    lifecycle = _lifecycle(trade)
    prices = SimpleNamespace(get_cached_price=AsyncMock(return_value=110.0))
    service = WebCommandService()

    await service.partial_close_user_trade(
        db_session, actor_telegram_id=83010, public_ref=trade.public_ref,
        close_percent=Decimal("20"), idempotency_key="partial-shared",
        lifecycle_service=lifecycle, price_service=prices,
    )
    with pytest.raises(WebCommandError, match="Idempotency key cannot be reused"):
        await service.partial_close_user_trade(
            db_session, actor_telegram_id=83010, public_ref=trade.public_ref,
            close_percent=Decimal("10"), idempotency_key="partial-shared",
            lifecycle_service=lifecycle, price_service=prices,
        )


async def test_partial_close_command_leaves_trade_unchanged_when_price_is_unavailable(db_session):
    trade = _trade(db_session, 83011, "USR-083011/T-0001")
    trade.open_size_percent = Decimal("100")
    db_session.commit()
    lifecycle = _lifecycle(trade)
    prices = SimpleNamespace(get_cached_price=AsyncMock(return_value=None))

    with pytest.raises(WebCommandError, match="Trusted market price is unavailable"):
        await WebCommandService().partial_close_user_trade(
            db_session, actor_telegram_id=83011, public_ref=trade.public_ref,
            close_percent=Decimal("10"), idempotency_key="partial-no-price",
            lifecycle_service=lifecycle, price_service=prices,
        )
    assert trade.status == UserTradeStatus.ACTIVATED
    assert trade.open_size_percent == Decimal("100")
    assert lifecycle.partial_close_user_trade_async.await_count == 0


async def test_breakeven_command_replays_without_a_second_lifecycle_change(db_session):
    trade = _trade(db_session, 83012, "USR-083012/T-0001")
    lifecycle = _lifecycle(trade)
    service = WebCommandService()

    first = await service.move_user_trade_stop_to_breakeven(
        db_session, actor_telegram_id=83012, public_ref=trade.public_ref,
        idempotency_key="breakeven-once-key", lifecycle_service=lifecycle,
    )
    replay = await service.move_user_trade_stop_to_breakeven(
        db_session, actor_telegram_id=83012, public_ref=trade.public_ref,
        idempotency_key="breakeven-once-key", lifecycle_service=lifecycle,
    )

    assert first == replay
    assert first == {
        "ok": True,
        "entity_type": "USER_TRADE",
        "public_ref": trade.public_ref,
        "status": UserTradeStatus.ACTIVATED.value,
        "stop_loss": 100.0,
        "replayed": False,
    }
    assert lifecycle.move_user_trade_stop_to_breakeven_async.await_count == 1


async def test_breakeven_command_rejects_pending_or_terminal_trade_before_lifecycle(db_session):
    pending = _trade(db_session, 83013, "USR-083013/T-0001", UserTradeStatus.PENDING_ACTIVATION)
    closed = _trade(db_session, 83013, "USR-083013/T-0002", UserTradeStatus.CLOSED)
    lifecycle = _lifecycle(pending)
    service = WebCommandService()

    with pytest.raises(WebCommandError, match="Only an activated"):
        await service.move_user_trade_stop_to_breakeven(
            db_session, actor_telegram_id=83013, public_ref=pending.public_ref,
            idempotency_key="breakeven-pending", lifecycle_service=lifecycle,
        )
    with pytest.raises(WebCommandError, match="already closed"):
        await service.move_user_trade_stop_to_breakeven(
            db_session, actor_telegram_id=83013, public_ref=closed.public_ref,
            idempotency_key="breakeven-closed", lifecycle_service=lifecycle,
        )
    assert lifecycle.move_user_trade_stop_to_breakeven_async.await_count == 0


async def test_pending_entry_update_replays_and_never_touches_an_activated_trade(db_session):
    pending = _trade(db_session, 83014, "USR-083014/T-0001", UserTradeStatus.PENDING_ACTIVATION)
    pending.targets = [{"price": "110", "close_percent": 100}]
    db_session.commit()
    lifecycle = _lifecycle(pending)
    service = WebCommandService()

    first = await service.update_pending_user_trade_entry(
        db_session, actor_telegram_id=83014, public_ref=pending.public_ref,
        entry=Decimal("101"), idempotency_key="entry-update-once", lifecycle_service=lifecycle,
    )
    replay = await service.update_pending_user_trade_entry(
        db_session, actor_telegram_id=83014, public_ref=pending.public_ref,
        entry=Decimal("101"), idempotency_key="entry-update-once", lifecycle_service=lifecycle,
    )
    assert first == replay
    assert first["entry"] == 101.0
    assert lifecycle.update_pending_user_trade_entry_async.await_count == 1


async def test_pending_entry_update_rejects_activated_or_invalid_entry_before_lifecycle(db_session):
    active = _trade(db_session, 83015, "USR-083015/T-0001")
    pending = _trade(db_session, 83015, "USR-083015/T-0002", UserTradeStatus.WATCHLIST)
    lifecycle = _lifecycle(active)
    service = WebCommandService()

    with pytest.raises(WebCommandError, match="Only a non-activated"):
        await service.update_pending_user_trade_entry(db_session, actor_telegram_id=83015, public_ref=active.public_ref, entry=Decimal("101"), idempotency_key="entry-active", lifecycle_service=lifecycle)
    with pytest.raises(WebCommandError, match="positive finite"):
        await service.update_pending_user_trade_entry(db_session, actor_telegram_id=83015, public_ref=pending.public_ref, entry=Decimal("0"), idempotency_key="entry-zero", lifecycle_service=lifecycle)
    assert lifecycle.update_pending_user_trade_entry_async.await_count == 0


@pytest.mark.parametrize("message", [
    "Cannot move to BE: live price unavailable, try again.",
    "Cannot move to BE: price is already beyond the breakeven level.",
])
async def test_breakeven_guard_refusal_is_a_webcommanderror_and_leaves_no_idempotency_record(db_session, message):
    trade = _trade(db_session, 83014, "USR-083014/T-0001")
    lifecycle = _lifecycle(trade)
    lifecycle.move_user_trade_stop_to_breakeven_async = AsyncMock(side_effect=ValueError(message))
    service = WebCommandService()
    kw = dict(actor_telegram_id=83014, public_ref=trade.public_ref, idempotency_key="breakeven-guard-key", lifecycle_service=lifecycle)

    with pytest.raises(WebCommandError) as first:
        await service.move_user_trade_stop_to_breakeven(db_session, **kw)
    assert str(first.value) == message

    # Not recorded, so the same key can succeed once the price is safe.
    async def ok(_t, _i, _s):
        trade.stop_loss = trade.entry
        return trade
    lifecycle.move_user_trade_stop_to_breakeven_async = AsyncMock(side_effect=ok)
    done = await service.move_user_trade_stop_to_breakeven(db_session, **kw)
    assert done["ok"] is True and done["replayed"] is False


async def test_breakeven_other_valueerror_is_not_swallowed_or_remapped(db_session):
    trade = _trade(db_session, 83015, "USR-083015/T-0001")
    lifecycle = _lifecycle(trade)
    lifecycle.move_user_trade_stop_to_breakeven_async = AsyncMock(side_effect=ValueError("some other upstream text"))
    with pytest.raises(ValueError) as e:
        await WebCommandService().move_user_trade_stop_to_breakeven(
            db_session, actor_telegram_id=83015, public_ref=trade.public_ref,
            idempotency_key="breakeven-other", lifecycle_service=lifecycle)
    assert type(e.value) is ValueError and str(e.value) == "some other upstream text"


async def test_breakeven_web_price_snapshot_is_taken_before_the_row_lock_and_passed_to_lifecycle(db_session, monkeypatch):
    from decimal import Decimal as _D
    from sqlalchemy.orm import Query
    trade = _trade(db_session, 83016, "USR-083016/T-0001")
    lifecycle = _lifecycle(trade)
    order = []

    async def snapshot(asset, market="Futures"):
        order.append(("snapshot", asset))
        return (asset, _D("105"))
    lifecycle.snapshot_breakeven_price_async = snapshot
    real = Query.with_for_update

    def spy(self, *a, **k):
        order.append("lock")
        return real(self, *a, **k)
    monkeypatch.setattr(Query, "with_for_update", spy)

    await WebCommandService().move_user_trade_stop_to_breakeven(
        db_session, actor_telegram_id=83016, public_ref=trade.public_ref,
        idempotency_key="breakeven-order", lifecycle_service=lifecycle)

    assert order[0] == ("snapshot", trade.asset) and "lock" in order and order.index("lock") > 0
    kw = lifecycle.move_user_trade_stop_to_breakeven_async.await_args.kwargs
    assert kw["be_price_snapshot"] == (trade.asset, _D("105"))


async def test_breakeven_web_without_snapshot_support_still_calls_lifecycle_without_kwarg(db_session):
    trade = _trade(db_session, 83017, "USR-083017/T-0001")
    lifecycle = _lifecycle(trade)  # no snapshot method on this double
    await WebCommandService().move_user_trade_stop_to_breakeven(
        db_session, actor_telegram_id=83017, public_ref=trade.public_ref,
        idempotency_key="breakeven-nosnap", lifecycle_service=lifecycle)
    assert lifecycle.move_user_trade_stop_to_breakeven_async.await_args.kwargs == {}


@pytest.mark.parametrize(("command", "fields"), [
    ("close_user_trade", {"needs_quote": True}),
    ("partial_close_user_trade", {"needs_quote": True, "close_percent": Decimal("25")}),
    ("move_user_trade_stop_to_breakeven", {}),
    ("update_pending_user_trade_entry", {"entry": Decimal("102")}),
    ("cancel_pending_user_trade", {}),
])
async def test_core_keeps_analyst_user_trade_commands_in_owner_scope(db_session, command, fields):
    foreign_trade = _trade(db_session, 83901, "USR-083901/T-0001")
    analyst = UserRepository(db_session).find_or_create(telegram_id=83902, user_type=UserType.ANALYST, is_active=True)
    lifecycle = _lifecycle(foreign_trade)
    prices = SimpleNamespace(get_cached_price=AsyncMock(return_value=110.0))
    kwargs = {key: value for key, value in fields.items() if key != "needs_quote"}
    if fields.get("needs_quote"):
        kwargs["price_service"] = prices
    with pytest.raises(WebCommandError, match="was not found"):
        await getattr(WebCommandService(), command)(
            db_session, actor_telegram_id=analyst.telegram_user_id, public_ref=foreign_trade.public_ref,
            idempotency_key="ownership-fixture", lifecycle_service=lifecycle, **kwargs,
        )
    assert foreign_trade.status == UserTradeStatus.ACTIVATED
    assert all(method.await_count == 0 for method in vars(lifecycle).values())
    assert prices.get_cached_price.await_count == 0
