# F-33: real LifecycleService.move_user_trade_stop_to_breakeven_async + real AlertService.build_triggers_index, synthetic SQLite, no network.
import asyncio, sys, os
from contextlib import nullcontext
from datetime import datetime, timezone
from decimal import Decimal as D
from unittest.mock import AsyncMock, MagicMock
sys.path.insert(0,'src')
os.environ.setdefault("DATABASE_URL","sqlite://"); os.environ.setdefault("TELEGRAM_BOT_TOKEN","123:fake"); os.environ.setdefault("ENV","test")
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from capitalguard.infrastructure.db.models.base import Base
from capitalguard.application.services import lifecycle_service as lm, alert_service as am
from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.application.services.alert_service import AlertService
from capitalguard.infrastructure.db.models import UserTrade, UserTradeStatus
from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository
eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool); Base.metadata.create_all(eng)
s = sessionmaker(bind=eng)()
lm.session_scope = lambda: nullcontext(s); am.session_scope = lambda: nullcontext(s)
repo = RecommendationRepository()
life = LifecycleService(repo=repo, notifier=MagicMock()); life._notify_trade_event = AsyncMock()
alert = AlertService(lifecycle_service=life, price_service=MagicMock(), repo=repo, strategy_engine=MagicMock())
life.alert_service = alert
user = UserRepository(s).find_or_create(telegram_id=777002, first_name="F33"); user.is_active=True
t = UserTrade(user_id=user.id, asset="BTCUSDT", side="LONG", entry=D("100"), stop_loss=D("90"), targets=[{"price":"120","close_percent":100.0}], status=UserTradeStatus.ACTIVATED); t.activated_at=datetime.now(timezone.utc)
s.add(t); s.commit()
def idx():
    return [(x.get('item_type'), x.get('stop_loss'), x.get('entry'), x.get('status')) for v in alert.active_triggers.values() for x in v]
async def main():
    await alert.build_triggers_index(); print("index before:", idx())
    await life.move_user_trade_stop_to_breakeven_async("777002", t.id, s)
    s.expire_all(); print("DB stop_loss after BE move:", s.get(UserTrade,t.id).stop_loss)
    print("index right after (no rebuild called by this path):", idx())
    await alert.build_triggers_index(); print("index after manual rebuild (stands for the 600s safety net):", idx())
asyncio.run(main())
