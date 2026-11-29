import asyncio, sys
from contextlib import nullcontext
from decimal import Decimal as D
from unittest.mock import AsyncMock, MagicMock
sys.path.insert(0, 'src')
import os
os.environ.setdefault("DATABASE_URL","sqlite://"); os.environ.setdefault("TELEGRAM_BOT_TOKEN","123:fake"); os.environ.setdefault("ENV","test")
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from capitalguard.infrastructure.db.models.base import Base
from capitalguard.application.services import lifecycle_service as lm
from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.infrastructure.db.models import UserTrade, UserTradeEvent, UserTradeStatus
from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository
from capitalguard.infrastructure.db.performance_repository import PerformanceRepository

eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
Base.metadata.create_all(eng)
s = sessionmaker(bind=eng)()
svc = LifecycleService(repo=RecommendationRepository(), notifier=MagicMock())
svc._notify_user_trade_update = AsyncMock()
async def cd(session, obj, rebuild_alerts=True): session.commit()
svc._commit_and_dispatch = AsyncMock(side_effect=cd)
lm.session_scope = lambda: nullcontext(s)
user = UserRepository(s).find_or_create(telegram_id=777001, first_name="F19"); user.is_active=True
def mk(targets, sl="95"):
    t = UserTrade(user_id=user.id, asset="BTCUSDT", side="LONG", entry=D("100"), stop_loss=D(sl), targets=targets, status=UserTradeStatus.ACTIVATED)
    from datetime import datetime, timezone
    t.activated_at = datetime.now(timezone.utc)
    s.add(t); s.commit(); return t
async def main():
    # Case 1: TP1 110 closes 50%, then SL 95 hits remaining 50%
    t1 = mk([{"price":"110","close_percent":50.0},{"price":"120","close_percent":50.0}])
    await svc.process_user_trade_tp_hit_event(t1.id, 1, D("110"))
    await svc.process_user_trade_sl_hit_event(t1.id, D("95"))
    # Case 2: TP1 110 closes 50%, TP2 120 closes rest (final)
    t2 = mk([{"price":"110","close_percent":50.0},{"price":"120","close_percent":50.0}])
    await svc.process_user_trade_tp_hit_event(t2.id, 1, D("110"))
    await svc.process_user_trade_tp_hit_event(t2.id, 2, D("120"))
    s.expire_all()
    for name,t,w in (("case1 TP1(50%@110)+SL(50%@95)",t1,D("0.5")*10+D("0.5")*-5),("case2 TP1(50%@110)+TP2(50%@120)",t2,D("0.5")*10+D("0.5")*20)):
        tt = s.get(UserTrade, t.id)
        print(name,"| status",tt.status,"| stored pnl_percentage",tt.pnl_percentage,"| size-weighted",w,"| events",[ (e.event_type, e.event_data.get('pnl')) for e in tt.events])
    print("summary:", {k:str(v) for k,v in PerformanceRepository(s).get_activated_portfolio_summary(user.id).items()})
asyncio.run(main())
from capitalguard.application.services.performance_service import PerformanceService
rep = PerformanceService(PerformanceRepository).get_trader_performance_report(s, user.id)
print("report keys:", sorted(rep)); print("report:", {k:rep[k] for k in ("win_rate_pct","aggregate_score","avg_trade_return_pct")})
print("hub reads total_pnl_pct ->", rep.get('total_pnl_pct','0%  (default shown to user)'))
