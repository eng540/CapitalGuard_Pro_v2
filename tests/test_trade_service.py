# --- tests/test_trade_service.py ---
from tests.reviewed_creation_fixture import persist_reviewed_fixture
import pytest
from decimal import Decimal
from unittest.mock import MagicMock, ANY, AsyncMock # Import AsyncMock
from datetime import datetime

# Application specific imports
from capitalguard.application.services.trade_service import TradeService
from capitalguard.application.services.creation_service import CreationService
from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.infrastructure.db.repository import UserRepository, RecommendationRepository # Needed for setup/verification
from capitalguard.infrastructure.db.models import User, UserTrade, UserTradeEvent, UserTradeStatus, Recommendation, RecommendationStatusEnum # Import ORM models
from capitalguard.domain.entities import (
    UserType,
    Recommendation as RecommendationEntity,
    RecommendationStatus as RecommendationStatusEntity,
)
from capitalguard.domain.value_objects import Symbol, Side, Price, Targets # Import Value Objects

# Mark tests as async
pytestmark = pytest.mark.asyncio

# --- Fixtures ---

@pytest.fixture
def mock_notifier() -> MagicMock:
    """Provides a mock TelegramNotifier with async methods."""
    notifier = MagicMock()
    # Mock methods used by TradeService as async
    notifier.post_to_channel = AsyncMock(return_value=(12345, 67890)) # Simulate success: (chat_id, msg_id)
    notifier.edit_recommendation_card_by_ids = AsyncMock(return_value=True)
    notifier.post_notification_reply = AsyncMock() # Doesn't need a specific return value
    return notifier

@pytest.fixture
def mock_market_data_service() -> MagicMock:
    """Provides a mock MarketDataService."""
    service = MagicMock()
    service.is_valid_symbol.return_value = True # Assume all symbols are valid for tests
    return service

@pytest.fixture
def mock_price_service() -> MagicMock:
    """Provides a mock PriceService with async methods."""
    service = MagicMock()
    # Mock get_cached_price as an async function
    service.get_cached_price = AsyncMock(return_value=Decimal("60500.0")) # Default mock price
    return service

@pytest.fixture
def trade_service_real_db(
    db_session, # Use the real DB session fixture
    mock_notifier: MagicMock,
    mock_market_data_service: MagicMock,
    mock_price_service: MagicMock
) -> TradeService:
    """
    Provides a TradeService instance using a real DB session
    but with mocked external dependencies (notifier, price, market data).
    """
    # Instantiate the real repository using the test session
    repo = RecommendationRepository()
    # Instantiate TradeService with real repo and mock externals
    creation_service = CreationService(
        repo=repo,
        notifier=mock_notifier,
        market_data_service=mock_market_data_service,
        price_service=mock_price_service,
    )
    lifecycle_service = LifecycleService(repo=repo, notifier=mock_notifier)
    service = TradeService(
        repo=repo,
        notifier=mock_notifier,
        market_data_service=mock_market_data_service,
        price_service=mock_price_service,
        creation_service=creation_service,
        lifecycle_service=lifecycle_service,
    )
    service.alert_service = MagicMock()
    service.alert_service.build_triggers_index = AsyncMock()
    service.alert_service.build_trigger_data_from_orm.return_value = None
    service.alert_service.add_trigger_data = AsyncMock()
    service.alert_service.remove_single_trigger = AsyncMock()
    creation_service.alert_service = service.alert_service
    creation_service.lifecycle_service = lifecycle_service
    lifecycle_service.alert_service = service.alert_service
    service.alert_service.price_service.get_binance_live_price = AsyncMock(return_value=105.0)  # fresh safe-side price for the BE guard
    return service

# --- Test Cases ---

async def test_create_trade_from_forwarding_success(trade_service_real_db: TradeService, db_session):
    """Tests successfully creating a UserTrade from parsed data."""
    # Arrange: Create a user
    user_repo = UserRepository(db_session)
    user = user_repo.find_or_create(telegram_id=999, first_name="Forwarder")
    user.is_active = True
    db_session.commit()

    trade_data = {
        "asset": "ADAUSDT", "side": "LONG",
        "entry": Decimal("1.5"), "stop_loss": Decimal("1.4"),
        "targets": [{"price": Decimal("1.6"), "close_percent": 50.0}, {"price": Decimal("1.7"), "close_percent": 50.0}]
    }
    original_text = "Forwarded: ADA LONG Entry 1.5 SL 1.4 TP 1.6@50 1.7@50"

    # Act
    result = await trade_service_real_db.create_trade_from_forwarding_async(
        user_id=str(user.telegram_user_id),
        trade_data=trade_data,
        original_text=original_text,
        db_session=db_session,
        status_to_set="WATCHLIST",
        original_published_at=None,
        channel_info=None,
    )

    # Assert
    assert result['success'] is True
    assert result['asset'] == "ADAUSDT"
    trade_id = result['trade_id']

    # Verify DB state
    saved_trade = db_session.query(UserTrade).filter(UserTrade.id == trade_id).first()
    assert saved_trade is not None
    assert saved_trade.user_id == user.id
    assert saved_trade.asset == "ADAUSDT"
    assert saved_trade.entry == Decimal("1.5")
    assert saved_trade.status == UserTradeStatus.WATCHLIST
    assert saved_trade.source_forwarded_text == original_text
    assert len(saved_trade.targets) == 2
    assert saved_trade.targets[0]['price'] == '1.6' # Stored as string

async def test_create_trade_from_forwarding_validation_fail(trade_service_real_db: TradeService, db_session):
    """Tests UserTrade creation failure due to invalid data (e.g., SL wrong side)."""
    # Arrange: Create a user
    user_repo = UserRepository(db_session)
    user = user_repo.find_or_create(telegram_id=998, first_name="ForwardFail")
    user.is_active = True
    db_session.commit()
    user_db_id = user.id

    invalid_trade_data = {
        "asset": "SOLUSDT", "side": "LONG",
        "entry": Decimal("150"), "stop_loss": Decimal("160"), # Invalid SL for LONG
        "targets": [{"price": Decimal("170"), "close_percent": 100.0}]
    }

    # Act
    result = await trade_service_real_db.create_trade_from_forwarding_async(
        user_id=str(user.telegram_user_id),
        trade_data=invalid_trade_data,
        original_text="Some text",
        db_session=db_session,
        status_to_set="WATCHLIST",
        original_published_at=None,
        channel_info=None,
    )

    # Assert
    assert result['success'] is False
    assert "LONG SL must be < Entry" in result['error']
    # Verify no trade was saved
    count = db_session.query(UserTrade).filter(UserTrade.user_id == user_db_id).count()
    assert count == 0


async def test_close_user_trade_success(trade_service_real_db: TradeService, db_session):
    """Tests successfully closing a UserTrade."""
    # Arrange: Create user and an open UserTrade
    user_repo = UserRepository(db_session)
    user = user_repo.find_or_create(telegram_id=888, first_name="Closer")
    user.is_active = True
    db_session.commit()

    open_trade = UserTrade(
        user_id=user.id, asset="DOTUSDT", side="SHORT",
        entry=Decimal("30"), stop_loss=Decimal("31"),
        targets=[{"price": "29", "close_percent": 100.0}], # Stored as string in DB
        status=UserTradeStatus.ACTIVATED
    )
    db_session.add(open_trade)
    db_session.commit()
    trade_id = open_trade.id

    # Act: Close the trade
    exit_price = Decimal("29.5")
    closed_trade_orm = await trade_service_real_db.close_user_trade_async(
        user_id=str(user.telegram_user_id),
        trade_id=trade_id,
        exit_price=exit_price,
        db_session=db_session
    )

    # Assert: Service response (ORM object)
    assert closed_trade_orm is not None
    assert closed_trade_orm.id == trade_id
    assert closed_trade_orm.status == UserTradeStatus.CLOSED
    assert closed_trade_orm.close_price == exit_price
    assert closed_trade_orm.closed_at is not None
    # Canonical unleveraged price return for SHORT: (entry - exit) / entry * 100.
    expected_pnl = (Decimal("30") - Decimal("29.5")) / Decimal("30") * 100
    # Compare Decimal results carefully
    assert abs(closed_trade_orm.pnl_percentage - expected_pnl) < Decimal("0.0001") # Check PnL calculation

    # Assert: Verify DB state after commit (implicit via decorator/context)
    # Re-query within the same session or a new one to confirm persistence
    db_session.expire(closed_trade_orm) # Force reload from DB
    refreshed_trade = db_session.query(UserTrade).filter(UserTrade.id == trade_id).first()
    assert refreshed_trade.status == UserTradeStatus.CLOSED
    assert refreshed_trade.close_price == exit_price


async def test_close_user_trade_unauthorized(trade_service_real_db: TradeService, db_session):
    """Tests that a user cannot close another user's trade."""
    # Arrange: User A creates trade, User B tries to close it
    user_repo = UserRepository(db_session)
    user_a = user_repo.find_or_create(telegram_id=777, first_name="Owner")
    user_b = user_repo.find_or_create(telegram_id=666, first_name="Other")
    user_a.is_active = True; user_b.is_active = True
    db_session.commit()

    trade_a = UserTrade(user_id=user_a.id, asset="LINKUSDT", side="LONG", entry=Decimal("20"), stop_loss=Decimal("19"), targets=[{"price":"21"}], status=UserTradeStatus.ACTIVATED)
    db_session.add(trade_a)
    db_session.commit()

    # Act & Assert: User B attempts to close User A's trade
    with pytest.raises(ValueError, match="Trade #.* not found"):
        await trade_service_real_db.close_user_trade_async(
            user_id=str(user_b.telegram_user_id), # User B's ID
            trade_id=trade_a.id,
            exit_price=Decimal("21"),
            db_session=db_session
        )
    # Verify trade A is still open
    db_session.expire(trade_a)
    reloaded_trade_a = db_session.query(UserTrade).filter(UserTrade.id == trade_a.id).first()
    assert reloaded_trade_a.status == UserTradeStatus.ACTIVATED

async def test_close_already_closed_user_trade(trade_service_real_db: TradeService, db_session):
    """Tests that closing an already closed trade is idempotent."""
    # Arrange: Create user and a closed UserTrade
    user_repo = UserRepository(db_session)
    user = user_repo.find_or_create(telegram_id=555, first_name="Repeater")
    user.is_active = True
    db_session.commit()

    closed_trade = UserTrade(
        user_id=user.id, asset="AAVEUSDT", side="LONG",
        entry=Decimal("100"), stop_loss=Decimal("95"), targets=[{"price": "105"}],
        status=UserTradeStatus.CLOSED, close_price=Decimal("105"), pnl_percentage=Decimal("5.0")
    )
    db_session.add(closed_trade)
    db_session.commit()
    trade_id = closed_trade.id

    # Act: Try to close it again
    result_orm = await trade_service_real_db.close_user_trade_async(
        user_id=str(user.telegram_user_id),
        trade_id=trade_id,
        exit_price=Decimal("106"), # Different price
        db_session=db_session
    )

    # Assert: Should return the original closed trade without changes
    assert result_orm is not None
    assert result_orm.id == trade_id
    assert result_orm.status == UserTradeStatus.CLOSED
    assert result_orm.close_price == Decimal("105") # Original price
    assert result_orm.pnl_percentage == Decimal("5.0") # Original PnL calculation


async def test_partial_close_user_trade_records_remaining_size_and_event(trade_service_real_db: TradeService, db_session):
    user = UserRepository(db_session).find_or_create(telegram_id=556, first_name="Partial")
    user.is_active = True
    trade = UserTrade(
        user_id=user.id, asset="BTCUSDT", side="LONG", entry=Decimal("100"),
        stop_loss=Decimal("95"), targets=[{"price": "110", "close_percent": 100.0}],
        status=UserTradeStatus.ACTIVATED, open_size_percent=Decimal("100"),
    )
    db_session.add(trade)
    db_session.commit()

    result = await trade_service_real_db.partial_close_user_trade_async(
        user_id=str(user.telegram_user_id), trade_id=trade.id,
        close_percent=Decimal("25"), exit_price=Decimal("110"), db_session=db_session,
    )

    assert result.status == UserTradeStatus.ACTIVATED
    assert result.open_size_percent == Decimal("75")
    assert result.close_price is None
    assert result.pnl_percentage is None
    event = db_session.query(UserTradeEvent).filter(
        UserTradeEvent.user_trade_id == trade.id,
        UserTradeEvent.event_type == "MANUAL_PARTIAL_CLOSE",
    ).one()
    assert event.event_data == {
        "price": "110", "amount": 25.0, "pnl": 10.0,
        "remaining_open_size_percent": 75.0, "mode": "MANUAL",
    }


async def test_partial_close_user_trade_rejects_full_or_foreign_trade(trade_service_real_db: TradeService, db_session):
    owner = UserRepository(db_session).find_or_create(telegram_id=557, first_name="PartialOwner")
    other = UserRepository(db_session).find_or_create(telegram_id=558, first_name="PartialOther")
    trade = UserTrade(
        user_id=owner.id, asset="ETHUSDT", side="LONG", entry=Decimal("100"),
        stop_loss=Decimal("95"), targets=[], status=UserTradeStatus.ACTIVATED,
        open_size_percent=Decimal("30"),
    )
    db_session.add(trade)
    db_session.commit()

    with pytest.raises(ValueError, match="less than the remaining"):
        await trade_service_real_db.partial_close_user_trade_async(
            user_id=str(owner.telegram_user_id), trade_id=trade.id,
            close_percent=Decimal("30"), exit_price=Decimal("110"), db_session=db_session,
        )
    with pytest.raises(ValueError, match="Trade #.* not found"):
        await trade_service_real_db.partial_close_user_trade_async(
            user_id=str(other.telegram_user_id), trade_id=trade.id,
            close_percent=Decimal("10"), exit_price=Decimal("110"), db_session=db_session,
        )
    db_session.refresh(trade)
    assert trade.open_size_percent == Decimal("30")


async def test_move_user_trade_stop_to_breakeven_records_auditable_event(trade_service_real_db: TradeService, db_session):
    user = UserRepository(db_session).find_or_create(telegram_id=559, first_name="Breakeven")
    trade = UserTrade(
        user_id=user.id, asset="SOLUSDT", side="LONG", entry=Decimal("100"),
        stop_loss=Decimal("95"), targets=[], status=UserTradeStatus.ACTIVATED,
    )
    db_session.add(trade)
    db_session.commit()

    result = await trade_service_real_db.move_user_trade_stop_to_breakeven_async(
        user_id=str(user.telegram_user_id), trade_id=trade.id, db_session=db_session,
    )

    assert result.status == UserTradeStatus.ACTIVATED
    assert result.stop_loss == Decimal("100")
    event = db_session.query(UserTradeEvent).filter(
        UserTradeEvent.user_trade_id == trade.id,
        UserTradeEvent.event_type == "MANUAL_STOP_MOVED_TO_BREAKEVEN",
    ).one()
    assert event.event_data == {
        "previous_stop_loss": "95", "new_stop_loss": "100",
        "reason": "BREAKEVEN", "mode": "MANUAL",
    }


async def test_move_user_trade_stop_to_breakeven_rejects_regression_or_foreign_trade(trade_service_real_db: TradeService, db_session):
    owner = UserRepository(db_session).find_or_create(telegram_id=560, first_name="BreakevenOwner")
    other = UserRepository(db_session).find_or_create(telegram_id=561, first_name="BreakevenOther")
    already_protected = UserTrade(
        user_id=owner.id, asset="ETHUSDT", side="SHORT", entry=Decimal("100"),
        stop_loss=Decimal("95"), targets=[], status=UserTradeStatus.ACTIVATED,
    )
    db_session.add(already_protected)
    db_session.commit()

    with pytest.raises(ValueError, match="already at or beyond"):
        await trade_service_real_db.move_user_trade_stop_to_breakeven_async(
            user_id=str(owner.telegram_user_id), trade_id=already_protected.id, db_session=db_session,
        )
    with pytest.raises(ValueError, match="Trade #.* not found"):
        await trade_service_real_db.move_user_trade_stop_to_breakeven_async(
            user_id=str(other.telegram_user_id), trade_id=already_protected.id, db_session=db_session,
        )
    db_session.refresh(already_protected)
    assert already_protected.stop_loss == Decimal("95")


async def test_update_pending_user_trade_entry_validates_financial_shape_and_records_event(trade_service_real_db: TradeService, db_session):
    user = UserRepository(db_session).find_or_create(telegram_id=562, first_name="PendingEntry")
    trade = UserTrade(user_id=user.id, asset="BTCUSDT", side="LONG", entry=Decimal("100"), stop_loss=Decimal("95"), targets=[{"price": "110", "close_percent": 100}], status=UserTradeStatus.PENDING_ACTIVATION)
    db_session.add(trade)
    db_session.commit()

    result = await trade_service_real_db.update_pending_user_trade_entry_async(user_id=str(user.telegram_user_id), trade_id=trade.id, new_entry=Decimal("101"), db_session=db_session)
    assert result.entry == Decimal("101")
    event = db_session.query(UserTradeEvent).filter(UserTradeEvent.user_trade_id == trade.id, UserTradeEvent.event_type == "MANUAL_PENDING_ENTRY_UPDATED").one()
    assert event.event_data == {"previous_entry": "100", "new_entry": "101", "mode": "MANUAL"}
    with pytest.raises(ValueError, match="LONG entry"):
        await trade_service_real_db.update_pending_user_trade_entry_async(user_id=str(user.telegram_user_id), trade_id=trade.id, new_entry=Decimal("94"), db_session=db_session)


async def test_update_pending_user_trade_entry_rejects_activated_history(trade_service_real_db: TradeService, db_session):
    user = UserRepository(db_session).find_or_create(telegram_id=563, first_name="ActiveEntry")
    trade = UserTrade(user_id=user.id, asset="BTCUSDT", side="LONG", entry=Decimal("100"), stop_loss=Decimal("95"), targets=[], status=UserTradeStatus.ACTIVATED)
    db_session.add(trade)
    db_session.commit()
    with pytest.raises(ValueError, match="non-activated"):
        await trade_service_real_db.update_pending_user_trade_entry_async(user_id=str(user.telegram_user_id), trade_id=trade.id, new_entry=Decimal("101"), db_session=db_session)

# --- Keep existing tests for Recommendation lifecycle (create, close, etc.) ---
# Example: Ensure create_and_publish still works
async def test_create_and_publish_recommendation_success(trade_service_real_db: TradeService, db_session, mock_notifier: MagicMock):
    """Tests successful creation and publication of an analyst Recommendation."""
    # Arrange: Create an analyst user
    user_repo = UserRepository(db_session)
    analyst = user_repo.find_or_create(telegram_id=111, first_name="Analyst", user_type=UserType.ANALYST)
    analyst.is_active = True
    db_session.commit()

    rec_data = {
        "asset": "BTCUSDT", "side": "LONG", "order_type": "LIMIT",
        "entry": Decimal("60000"), "stop_loss": Decimal("59000"),
        "targets": [{"price": Decimal("61000"), "close_percent": 100.0}],
        "notes": "Test note", "market": "Futures"
    }

    # Act
    created_rec_entity, report = await persist_reviewed_fixture(trade_service_real_db,
        user_id=str(analyst.telegram_user_id),
        db_session=db_session,
        **rec_data
    )

    # Assert
    assert created_rec_entity is not None
    assert created_rec_entity.id is not None
    assert created_rec_entity.asset.value == "BTCUSDT"
    assert created_rec_entity.status == RecommendationStatusEntity.PENDING # Limit order starts pending
    assert created_rec_entity.analyst_id == analyst.id

    # Publishing is intentionally queued for the background worker.
    assert report == {"queued": True, "success": [], "failed": []}

    # Verify DB state
    saved_rec_orm = db_session.query(Recommendation).filter(Recommendation.id == created_rec_entity.id).first()
    assert saved_rec_orm is not None
    assert saved_rec_orm.analyst_id == analyst.id
    assert saved_rec_orm.status == RecommendationStatusEnum.PENDING


# --- END of test_trade_service.py update ---


async def test_trader_history_includes_closed_user_trade(trade_service_real_db: TradeService, db_session):
    user = UserRepository(db_session).find_or_create(telegram_id=92301, first_name="HistoryTrader")
    user.is_active = True
    closed_trade = UserTrade(
        user_id=user.id,
        asset="SOLUSDT",
        side="LONG",
        entry=Decimal("100"),
        stop_loss=Decimal("95"),
        targets=[{"price": "105", "close_percent": 100.0}],
        status=UserTradeStatus.CLOSED,
        close_price=Decimal("105"),
        pnl_percentage=Decimal("5.0"),
    )
    db_session.add(closed_trade)
    db_session.commit()

    history = trade_service_real_db.get_history_for_user(
        db_session,
        str(user.telegram_user_id),
    )

    assert len(history) == 1
    item = history[0]
    assert item.is_user_trade is True
    assert item.unified_status == "CLOSED"
    assert item.exit_price == 105.0
    assert item.final_pnl_percentage == 5.0


async def test_breakeven_move_refreshes_trigger_index(trade_service_real_db: TradeService, db_session):
    """F-33/F-57: the in-memory trigger keeps the old SL unless the index is refreshed."""
    user = UserRepository(db_session).find_or_create(telegram_id=5591, first_name="BeIdx")
    trade = UserTrade(user_id=user.id, asset="SOLUSDT", side="LONG", entry=Decimal("100"),
                      stop_loss=Decimal("95"), targets=[], status=UserTradeStatus.ACTIVATED)
    db_session.add(trade)
    db_session.commit()
    alert = trade_service_real_db.alert_service
    alert.schedule_rebuild_index.reset_mock()
    await trade_service_real_db.move_user_trade_stop_to_breakeven_async(
        user_id=str(user.telegram_user_id), trade_id=trade.id, db_session=db_session)
    assert alert.schedule_rebuild_index.call_count == 1


async def test_pending_entry_edit_refreshes_trigger_index(trade_service_real_db: TradeService, db_session):
    user = UserRepository(db_session).find_or_create(telegram_id=5621, first_name="PeIdx")
    trade = UserTrade(user_id=user.id, asset="BTCUSDT", side="LONG", entry=Decimal("100"),
                      stop_loss=Decimal("95"), targets=[{"price": "110", "close_percent": 100}],
                      status=UserTradeStatus.PENDING_ACTIVATION)
    db_session.add(trade)
    db_session.commit()
    alert = trade_service_real_db.alert_service
    alert.schedule_rebuild_index.reset_mock()
    await trade_service_real_db.update_pending_user_trade_entry_async(
        user_id=str(user.telegram_user_id), trade_id=trade.id, new_entry=Decimal("101"), db_session=db_session)
    assert alert.schedule_rebuild_index.call_count == 1


# --- F-33/F-57: tick vs rebuild outcome with real Enum triggers ---------------------------

class _TickLife:
    def __init__(self):
        self.calls = []

    async def process_user_trade_sl_hit_event(self, item_id, price):
        self.calls.append(("sl_hit", item_id, price))

    async def process_user_trade_activation_event(self, item_id):
        self.calls.append(("activated", item_id))

    async def process_user_trade_invalidation_event(self, item_id, price):
        self.calls.append(("invalidated", item_id, price))


async def _tick_outcome(trigger, low, high):
    import asyncio
    from capitalguard.application.services.alert_service import AlertService
    from capitalguard.application.strategy.engine import StrategyEngine
    life = _TickLife()
    svc = AlertService(life, None, None, StrategyEngine(lifecycle_service=None))
    svc._triggers_lock = asyncio.Lock()
    key = "%s:Futures" % trigger["asset"].upper()
    svc.active_triggers[key] = [trigger]
    q = asyncio.Queue()
    q.put_nowait({"symbol": trigger["asset"], "market": "Futures", "low": str(low), "high": str(high), "close": str(low)})
    task = asyncio.ensure_future(svc._symbol_worker(key, q))
    await asyncio.wait_for(q.join(), 5)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    return life.calls


def _trigger_for(db_session, trade_id):
    got = [t for t in RecommendationRepository().list_all_active_triggers_data(db_session)
           if t.get("item_type") == "user_trade" and t.get("id") == trade_id]
    assert len(got) == 1
    return got[0]


async def test_breakeven_stale_trigger_vs_rebuilt_trigger_tick_outcome(trade_service_real_db: TradeService, db_session):
    user = UserRepository(db_session).find_or_create(telegram_id=5592, first_name="BeTick")
    trade = UserTrade(user_id=user.id, asset="SOLUSDT", side="LONG", entry=Decimal("100"),
                      stop_loss=Decimal("95"), targets=[{"price": "110", "close_percent": 100}], status=UserTradeStatus.ACTIVATED)
    db_session.add(trade)
    db_session.commit()
    stale = _trigger_for(db_session, trade.id)
    assert isinstance(stale["status"], UserTradeStatus)  # real Enum, as in production
    await trade_service_real_db.move_user_trade_stop_to_breakeven_async(
        user_id=str(user.telegram_user_id), trade_id=trade.id, db_session=db_session)
    rebuilt = _trigger_for(db_session, trade.id)
    assert stale["stop_loss"] == Decimal("95") and rebuilt["stop_loss"] == Decimal("100")
    # A dip to 99 hits the new breakeven stop, not the old one. Only the rebuilt trigger sees it.
    assert await _tick_outcome(stale, 99, 101) == []
    # Fill guard: the candle closes at 99 below the 100 stop, so the LONG fill is min(stop, observed)=99.
    assert await _tick_outcome(rebuilt, 99, 101) == [("sl_hit", trade.id, Decimal("99"))]


async def test_pending_entry_stale_trigger_vs_rebuilt_trigger_tick_outcome(trade_service_real_db: TradeService, db_session):
    user = UserRepository(db_session).find_or_create(telegram_id=5622, first_name="PeTick")
    trade = UserTrade(user_id=user.id, asset="BTCUSDT", side="LONG", entry=Decimal("100"),
                      stop_loss=Decimal("95"), targets=[{"price": "110", "close_percent": 100}],
                      status=UserTradeStatus.PENDING_ACTIVATION)
    db_session.add(trade)
    db_session.commit()
    stale = _trigger_for(db_session, trade.id)
    assert isinstance(stale["status"], UserTradeStatus)
    await trade_service_real_db.update_pending_user_trade_entry_async(
        user_id=str(user.telegram_user_id), trade_id=trade.id, new_entry=Decimal("101"), db_session=db_session)
    rebuilt = _trigger_for(db_session, trade.id)
    assert stale["entry"] == Decimal("100") and rebuilt["entry"] == Decimal("101")
    # A tick reaching 100.5 activates at the new entry 101, not the old 100.
    assert await _tick_outcome(stale, 100.5, 103) == []
    assert await _tick_outcome(rebuilt, 100.5, 103) == [("activated", trade.id)]


async def test_user_trade_be_move_refused_when_price_beyond_breakeven_and_stop_unchanged(trade_service_real_db: TradeService, db_session):
    user = UserRepository(db_session).find_or_create(telegram_id=5593, first_name="BeGuard")
    trade = UserTrade(user_id=user.id, asset="SOLUSDT", side="LONG", entry=Decimal("100"),
                      stop_loss=Decimal("95"), targets=[], status=UserTradeStatus.ACTIVATED)
    db_session.add(trade)
    db_session.commit()
    trade_service_real_db.alert_service.price_service.get_binance_live_price = AsyncMock(return_value=99.0)
    with pytest.raises(ValueError, match="beyond the breakeven"):
        await trade_service_real_db.move_user_trade_stop_to_breakeven_async(
            user_id=str(user.telegram_user_id), trade_id=trade.id, db_session=db_session)
    db_session.refresh(trade)
    assert trade.stop_loss == Decimal("95")
    trade_service_real_db.alert_service.price_service.get_binance_live_price = AsyncMock(return_value=None)
    with pytest.raises(ValueError, match="unavailable"):
        await trade_service_real_db.move_user_trade_stop_to_breakeven_async(
            user_id=str(user.telegram_user_id), trade_id=trade.id, db_session=db_session)
    db_session.refresh(trade)
    assert trade.stop_loss == Decimal("95")


async def test_user_trade_be_refuses_when_row_changes_between_price_fetch_and_lock(trade_service_real_db: TradeService, db_session):
    user = UserRepository(db_session).find_or_create(telegram_id=5594, first_name="BeRace")
    trade = UserTrade(user_id=user.id, asset="SOLUSDT", side="LONG", entry=Decimal("100"),
                      stop_loss=Decimal("95"), targets=[], status=UserTradeStatus.ACTIVATED)
    db_session.add(trade)
    db_session.commit()
    order = []

    async def price_then_change_asset(symbol, market="Futures"):
        order.append(("fetch", symbol, market))
        db_session.query(UserTrade).filter(UserTrade.id == trade.id).update({"asset": "ETHUSDT"})
        db_session.flush()
        return 105.0
    trade_service_real_db.alert_service.price_service.get_binance_live_price = price_then_change_asset
    with pytest.raises(ValueError, match="unavailable"):
        await trade_service_real_db.move_user_trade_stop_to_breakeven_async(
            user_id=str(user.telegram_user_id), trade_id=trade.id, db_session=db_session)
    assert order == [("fetch", "SOLUSDT", "Futures")]
    db_session.refresh(trade)
    assert trade.stop_loss == Decimal("95")


async def test_user_trade_be_with_caller_snapshot_uses_it_and_never_fetches_under_the_lock(trade_service_real_db: TradeService, db_session):
    user = UserRepository(db_session).find_or_create(telegram_id=5595, first_name="BeSnap", is_active=True)
    trade = UserTrade(user_id=user.id, asset="SOLUSDT", side="LONG", entry=Decimal("100"),
                      stop_loss=Decimal("95"), targets=[], status=UserTradeStatus.ACTIVATED)
    db_session.add(trade)
    db_session.commit()
    fetch = AsyncMock(return_value=150.0)  # would be safe: must not be consulted when a snapshot is supplied
    trade_service_real_db.alert_service.price_service.get_binance_live_price = fetch
    with pytest.raises(ValueError, match="beyond the breakeven"):
        await trade_service_real_db.lifecycle_service.move_user_trade_stop_to_breakeven_async(
            str(user.telegram_user_id), trade.id, db_session, be_price_snapshot=(("SOLUSDT", "Futures"), Decimal("99")))
    assert fetch.await_count == 0
    # asset in the snapshot differs from the locked row: refuse as unavailable, stop unchanged
    with pytest.raises(ValueError, match="unavailable"):
        await trade_service_real_db.lifecycle_service.move_user_trade_stop_to_breakeven_async(
            str(user.telegram_user_id), trade.id, db_session, be_price_snapshot=(("ETHUSDT", "Futures"), Decimal("150")))
    # a missing snapshot price refuses
    with pytest.raises(ValueError, match="unavailable"):
        await trade_service_real_db.lifecycle_service.move_user_trade_stop_to_breakeven_async(
            str(user.telegram_user_id), trade.id, db_session, be_price_snapshot=(("SOLUSDT", "Futures"), None))
    db_session.refresh(trade)
    assert trade.stop_loss == Decimal("95") and fetch.await_count == 0
    # a safe snapshot succeeds
    await trade_service_real_db.lifecycle_service.move_user_trade_stop_to_breakeven_async(
        str(user.telegram_user_id), trade.id, db_session, be_price_snapshot=(("SOLUSDT", "Futures"), Decimal("105")))
    db_session.refresh(trade)
    assert trade.stop_loss == Decimal("100")


def _be_trade_with_source(db_session, tg_id, market, source_type="TRACKED_RECOMMENDATION", link=True):
    user = UserRepository(db_session).find_or_create(telegram_id=tg_id, first_name=f"BeMkt{tg_id}", is_active=True)
    rec_id = None
    if link:
        rec = Recommendation(analyst_id=user.id, asset="SOLUSDT", side="LONG", entry=Decimal("100"),
                             stop_loss=Decimal("95"), targets=[], status=RecommendationStatusEnum.ACTIVE, market=market)
        db_session.add(rec)
        db_session.flush()
        rec_id = rec.id
    trade = UserTrade(user_id=user.id, asset="SOLUSDT", side="LONG", entry=Decimal("100"), stop_loss=Decimal("95"),
                      targets=[], status=UserTradeStatus.ACTIVATED, source_recommendation_id=rec_id, source_type=source_type)
    db_session.add(trade)
    db_session.commit()
    return user, trade


async def test_user_trade_be_uses_source_recommendation_market_spot_vs_futures(trade_service_real_db: TradeService, db_session):
    for tg, market, expected in ((5601, "Spot", "Spot"), (5602, "futures", "Futures")):
        user, trade = _be_trade_with_source(db_session, tg, market)
        calls = []

        async def fetch(symbol, mkt="Futures", _c=calls):
            _c.append((symbol, mkt))
            return 105.0
        trade_service_real_db.alert_service.price_service.get_binance_live_price = fetch
        await trade_service_real_db.move_user_trade_stop_to_breakeven_async(
            user_id=str(user.telegram_user_id), trade_id=trade.id, db_session=db_session)
        assert calls == [("SOLUSDT", expected)]
        db_session.refresh(trade)
        assert trade.stop_loss == Decimal("100")


@pytest.mark.parametrize("tg,market,source_type,link", [
    (5603, None, "TRACKED_RECOMMENDATION", True),      # source market NULL
    (5604, "Margin", "TRACKED_RECOMMENDATION", True),  # unknown market value
    (5605, None, "TRACKED_RECOMMENDATION", False),     # tracked but source link gone
])
async def test_user_trade_be_refuses_when_source_market_is_ambiguous(trade_service_real_db: TradeService, db_session, tg, market, source_type, link):
    user, trade = _be_trade_with_source(db_session, tg, market, source_type, link)
    if link:  # the ORM default turns None into Futures on insert, so force the NULL/unknown value afterwards
        db_session.query(Recommendation).filter(Recommendation.id == trade.source_recommendation_id).update({"market": market})
        db_session.commit()
    fetch = AsyncMock(return_value=105.0)
    trade_service_real_db.alert_service.price_service.get_binance_live_price = fetch
    with pytest.raises(ValueError, match="unavailable"):
        await trade_service_real_db.move_user_trade_stop_to_breakeven_async(
            user_id=str(user.telegram_user_id), trade_id=trade.id, db_session=db_session)
    assert fetch.await_count == 0
    db_session.refresh(trade)
    assert trade.stop_loss == Decimal("95")


async def test_user_trade_be_manual_without_source_keeps_documented_futures_assumption(trade_service_real_db: TradeService, db_session):
    user, trade = _be_trade_with_source(db_session, 5606, None, source_type="FORWARD", link=False)
    calls = []

    async def fetch(symbol, mkt="Futures"):
        calls.append(mkt)
        return 105.0
    trade_service_real_db.alert_service.price_service.get_binance_live_price = fetch
    await trade_service_real_db.move_user_trade_stop_to_breakeven_async(
        user_id=str(user.telegram_user_id), trade_id=trade.id, db_session=db_session)
    assert calls == ["Futures"]


async def test_user_trade_be_refuses_when_source_market_changes_between_fetch_and_lock(trade_service_real_db: TradeService, db_session):
    user, trade = _be_trade_with_source(db_session, 5607, "Spot")

    async def fetch_then_flip(symbol, mkt="Futures"):
        db_session.query(Recommendation).filter(Recommendation.id == trade.source_recommendation_id).update({"market": "Futures"})
        db_session.flush()
        return 105.0
    trade_service_real_db.alert_service.price_service.get_binance_live_price = fetch_then_flip
    with pytest.raises(ValueError, match="unavailable"):
        await trade_service_real_db.move_user_trade_stop_to_breakeven_async(
            user_id=str(user.telegram_user_id), trade_id=trade.id, db_session=db_session)
    db_session.refresh(trade)
    assert trade.stop_loss == Decimal("95")


async def test_web_be_snapshot_uses_source_market_with_real_lifecycle(trade_service_real_db: TradeService, db_session):
    from capitalguard.application.services.web_command_service import WebCommandService
    user, trade = _be_trade_with_source(db_session, 5608, "Spot")
    trade.public_ref = "USR-005608/T-0001"
    db_session.commit()
    calls = []

    async def fetch(symbol, mkt="Futures"):
        calls.append(mkt)
        return 105.0
    trade_service_real_db.alert_service.price_service.get_binance_live_price = fetch
    await WebCommandService().move_user_trade_stop_to_breakeven(
        db_session, actor_telegram_id=5608, public_ref=trade.public_ref,
        idempotency_key="be-spot-web", lifecycle_service=trade_service_real_db.lifecycle_service)
    assert calls == ["Spot"]
    db_session.refresh(trade)
    assert trade.stop_loss == Decimal("100")


@pytest.mark.parametrize("tg,market,source_type,link", [
    (5611, None, "TRACKED_RECOMMENDATION", True),
    (5612, "Margin", "TRACKED_RECOMMENDATION", True),
    (5613, None, "TRACKED_RECOMMENDATION", False),
])
async def test_web_be_ambiguous_source_market_is_refused_with_real_lifecycle(trade_service_real_db: TradeService, db_session, tg, market, source_type, link):
    from capitalguard.application.services.web_command_service import WebCommandService, WebCommandError
    from capitalguard.infrastructure.db.models import WebCommandAudit
    user, trade = _be_trade_with_source(db_session, tg, market, source_type, link)
    if link:
        db_session.query(Recommendation).filter(Recommendation.id == trade.source_recommendation_id).update({"market": market})
    trade.public_ref = f"USR-{tg:06d}/T-0001"
    db_session.commit()
    events_before = db_session.query(UserTradeEvent).filter(UserTradeEvent.user_trade_id == trade.id).count()
    fetch = AsyncMock(return_value=105.0)  # a safe price: a fail-open mutant would move the stop
    trade_service_real_db.alert_service.price_service.get_binance_live_price = fetch
    with pytest.raises(WebCommandError, match="unavailable"):
        await WebCommandService().move_user_trade_stop_to_breakeven(
            db_session, actor_telegram_id=tg, public_ref=trade.public_ref,
            idempotency_key=f"be-ambiguous-{tg}", lifecycle_service=trade_service_real_db.lifecycle_service)
    assert fetch.await_count == 0
    db_session.refresh(trade)
    assert trade.stop_loss == Decimal("95")
    assert db_session.query(UserTradeEvent).filter(UserTradeEvent.user_trade_id == trade.id).count() == events_before
    audit = db_session.query(WebCommandAudit).filter(WebCommandAudit.idempotency_key == f"be-ambiguous-{tg}").one()
    assert audit.status == "REFUSED" and audit.response_json["reason"] == "COMMAND_REFUSED"


def test_real_trigger_builder_flags_close_fill_by_source_venue(db_session):
    cases = [(5621, "Spot", "TRACKED_RECOMMENDATION", True, False), (5622, "Futures", "TRACKED_RECOMMENDATION", True, True),
             (5623, None, "TRACKED_RECOMMENDATION", False, False), (5624, None, "FORWARD", False, True)]
    ids = {}
    for tg, market, st, link, _ in cases:
        user, trade = _be_trade_with_source(db_session, tg, market, st, link)
        trade.targets = [{"price": "110", "close_percent": 100}]
        db_session.commit()
        ids[trade.id] = tg
    got = {t["id"]: t["close_fill_ok"] for t in RecommendationRepository().list_all_active_triggers_data(db_session)
           if t.get("item_type") == "user_trade" and t["id"] in ids}
    assert {ids[k]: v for k, v in got.items()} == {tg: exp for tg, _, _, _, exp in cases}


def test_alert_service_builder_flags_close_fill_by_source_venue(db_session):
    from capitalguard.application.services.alert_service import AlertService
    svc = AlertService.__new__(AlertService)
    cases = [(5631, "Spot", "TRACKED_RECOMMENDATION", True, False), (5632, "Futures", "TRACKED_RECOMMENDATION", True, True),
             (5633, None, "TRACKED_RECOMMENDATION", False, False), (5634, None, "FORWARD", False, True),
             (5635, "Margin", "TRACKED_RECOMMENDATION", True, False)]
    for tg, market, st, link, expected in cases:
        user, trade = _be_trade_with_source(db_session, tg, market, st, link)
        if link:
            db_session.query(Recommendation).filter(Recommendation.id == trade.source_recommendation_id).update({"market": market})
        trade.targets = [{"price": "110", "close_percent": 100}]
        db_session.commit()
        db_session.refresh(trade)
        data = svc.build_trigger_data_from_orm(trade)
        assert data is not None and data["item_type"] == "user_trade"
        assert data["close_fill_ok"] is expected, (tg, market, st, link)
