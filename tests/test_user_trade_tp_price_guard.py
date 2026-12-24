"""AUTO user-trade TP hit must refuse a bad trigger price before any write (real PG)."""
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest

from capitalguard.application.services import lifecycle_service as ls_mod
from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.domain.entities import UserType
from capitalguard.infrastructure.db.models import UserTrade, UserTradeEvent, UserTradeStatusEnum
from capitalguard.infrastructure.db.repository import UserRepository
from tests.test_zero_price_close import _scope_for, pg_session  # noqa: F401


async def _run(session, monkeypatch, tg_id, price):
    user = UserRepository(session).find_or_create(telegram_id=tg_id, user_type=UserType.TRADER, first_name="T")
    t = UserTrade(user_id=user.id, asset="BTCUSDT", side="LONG", entry=Decimal("100"), stop_loss=Decimal("95"),
                  targets=[{"price": str(price), "close_percent": 100}], status=UserTradeStatusEnum.ACTIVATED,
                  open_size_percent=Decimal("100"))
    session.add(t)
    session.commit()
    tid = t.id
    life = LifecycleService(None, notifier=None)
    life._notify_trade_event = AsyncMock()
    # Outputs-C: the notice is staged inside the event transaction and
    # flushed by the REAL _commit_and_dispatch; mocking that commit away
    # would strand the staged notice and prove nothing about delivery.
    monkeypatch.setattr(ls_mod, "session_scope", _scope_for(session))
    err = None
    try:
        await life.process_user_trade_tp_hit_event(tid, 1, Decimal(str(price)))
    except Exception as e:  # noqa: BLE001
        err = e
    session.expire_all()
    f = session.get(UserTrade, tid)
    events = [e.event_type for e in session.query(UserTradeEvent).filter(UserTradeEvent.user_trade_id == tid)]
    return err, f, events, life


@pytest.mark.asyncio
@pytest.mark.parametrize("price", ["0", "-5"])
async def test_bad_stored_target_writes_nothing(pg_session, monkeypatch, price):
    err, f, events, life = await _run(pg_session, monkeypatch, 78100 + abs(int(price)), price)
    assert isinstance(err, ValueError) and err.args == ("Exit price invalid.",)
    assert f.status == UserTradeStatusEnum.ACTIVATED and f.close_price is None and f.pnl_percentage is None
    assert str(f.open_size_percent) == "100.00" and events == []
    assert life._notify_trade_event.await_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [None, Decimal("NaN")])
async def test_none_or_nan_price_refused_before_session(bad):
    life = LifecycleService(None, notifier=None)
    with pytest.raises(ValueError) as ei:
        await life.process_user_trade_tp_hit_event(1, 1, bad)
    assert ei.value.args == ("Exit price invalid.",)


@pytest.mark.asyncio
async def test_valid_target_unchanged(pg_session, monkeypatch):
    err, f, events, life = await _run(pg_session, monkeypatch, 78200, "110")
    assert err is None and f.status == UserTradeStatusEnum.CLOSED and str(f.close_price) == "110.00000000"
    # One event, one private notice: the final target IS the close, so
    # outputs-C sends a single final-target notice, not target + close.
    assert events == ["TP1_HIT"] and life._notify_trade_event.await_count == 1
    assert "تحقق الهدف الأخير" in life._notify_trade_event.await_args.args[2]
