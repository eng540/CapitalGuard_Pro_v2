"""Characterization: engine trailing action -> real LifecycleService.update_sl_for_user_async on a real DB row.
LONG entry 100, SL 95, trailing 5 percent, tick high 120 gives engine action SL 114. The lifecycle validator treats
every SL update as an initial SL ("LONG SL must be < Entry"), so the profit-stop write is rejected and the stored SL
does not move. This documents CURRENT behavior (a defect candidate); it should flip when the validator is split
into initial-SL and profit-SL rules."""
import asyncio
import contextlib
from decimal import Decimal
from unittest.mock import MagicMock

from capitalguard.application.services import alert_service as als
from capitalguard.application.services.alert_service import AlertService
from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.application.strategy.engine import StrategyEngine
from capitalguard.domain.entities import OrderType, RecommendationStatus
from capitalguard.infrastructure.db.models import Recommendation
from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository


def test_engine_profit_sl_action_is_rejected_by_lifecycle_initial_sl_validator(db_session, monkeypatch):
    @contextlib.contextmanager
    def sc():
        yield db_session

    monkeypatch.setattr(als, "session_scope", sc)
    user = UserRepository(db_session).find_or_create(telegram_id=8821, first_name="An")
    rec = Recommendation(
        analyst_id=user.id, asset="BTCUSDT", side="LONG", entry=Decimal("100"), stop_loss=Decimal("95"),
        targets=[{"price": "200", "close_percent": 100}], status=RecommendationStatus.ACTIVE, order_type=OrderType.MARKET,
        profit_stop_mode="TRAILING", profit_stop_trailing_value=Decimal("5"), profit_stop_active=True,
    )
    db_session.add(rec)
    db_session.commit()
    repo = RecommendationRepository()
    life = LifecycleService(repo=repo, notifier=MagicMock())
    svc = AlertService(life, MagicMock(), repo, StrategyEngine(lifecycle_service=None))
    svc._triggers_lock = asyncio.Lock()
    svc._workers_lock = asyncio.Lock()
    life.alert_service = svc
    svc.schedule_rebuild_index = lambda: True
    asyncio.run(svc.build_triggers_index())

    async def go():
        q = asyncio.Queue()
        q.put_nowait({"symbol": "BTCUSDT", "market": "Futures", "low": "118", "high": "120", "close": "119"})
        task = asyncio.ensure_future(svc._symbol_worker("BTCUSDT:Futures", q))
        await asyncio.wait_for(q.join(), 5)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    # the engine does emit the action (proved by test_engine_enum_worker); the lifecycle write is rejected
    asyncio.run(go())
    db_session.refresh(rec)
    assert rec.stop_loss == Decimal("95")
    try:
        asyncio.run(life.update_sl_for_user_async(rec.id, str(user.telegram_user_id), Decimal("114"), db_session))
    except ValueError as e:
        assert str(e) == "Invalid SL: LONG SL must be < Entry."
    else:
        raise AssertionError("expected the initial-SL validator to reject a profit SL above entry")
