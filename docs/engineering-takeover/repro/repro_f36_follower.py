# F-36: _sync_tracked_trades_from_recommendation("SOURCE_CLOSED") vs follower trades in CANCELLED / PENDING states. Real LifecycleService, synthetic SQLite.
import asyncio, sys, os
from contextlib import nullcontext
from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
sys.path.insert(0,'src')
os.environ.setdefault("DATABASE_URL","sqlite://"); os.environ.setdefault("TELEGRAM_BOT_TOKEN","123:fake"); os.environ.setdefault("ENV","test")
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from capitalguard.infrastructure.db.models.base import Base
from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.infrastructure.db.models import UserTrade, UserTradeStatus
from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository
eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool); Base.metadata.create_all(eng)
s = sessionmaker(bind=eng)()
svc = LifecycleService(repo=RecommendationRepository(), notifier=MagicMock()); svc._notify_trade_event = AsyncMock()
user = UserRepository(s).find_or_create(telegram_id=777003, first_name="F36")
def mk(status):
    t = UserTrade(user_id=user.id, asset="BTCUSDT", side="LONG", entry=D("100"), stop_loss=D("90"), targets=[{"price":"120","close_percent":100.0}], status=status, source_type="TRACKED_RECOMMENDATION", source_recommendation_id=1)
    s.add(t); s.commit(); return t
ts = {st.name: mk(st) for st in (UserTradeStatus.CANCELLED, UserTradeStatus.WATCHLIST, UserTradeStatus.PENDING_ACTIVATION)}
async def main():
    await svc._sync_tracked_trades_from_recommendation(s, SimpleNamespace(id=1), "SOURCE_CLOSED", {"price": 110.0}, mode="AUTO")
    s.commit(); s.expire_all()
    for n,t in ts.items():
        tt = s.get(UserTrade, t.id); print(f"before={n:19s} -> after status={tt.status.name} close_price={tt.close_price} pnl={tt.pnl_percentage} activated_at={tt.activated_at}")
asyncio.run(main())
