# F-75: AlertService.build_trigger_data_from_orm (incremental) vs repository.list_all_active_triggers_data (full rebuild). Synthetic SQLite, no network.
import sys, os
from datetime import datetime, timezone
from decimal import Decimal as D
from unittest.mock import MagicMock
sys.path.insert(0,'src')
os.environ.setdefault("DATABASE_URL","sqlite://"); os.environ.setdefault("TELEGRAM_BOT_TOKEN","123:fake"); os.environ.setdefault("ENV","test")
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from capitalguard.infrastructure.db.models.base import Base
import capitalguard.application.services
from capitalguard.application.services.alert_service import AlertService
from capitalguard.infrastructure.db.models import UserTrade, UserTradeStatus, Recommendation
from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository
eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool); Base.metadata.create_all(eng)
s = sessionmaker(bind=eng)()
repo = RecommendationRepository()
u = UserRepository(s).find_or_create(telegram_id=777003, first_name="F75"); u.is_active=True; s.flush()
r = Recommendation(analyst_id=u.id, asset="BTCUSDT", side="LONG", entry=D("100"), stop_loss=D("90"), targets=[{"price":"120","close_percent":100.0}], market="Futures")
r.profit_stop_mode="FIXED"; r.profit_stop_price=D("110"); r.profit_stop_active=False
s.add(r); s.flush()
t = UserTrade(user_id=u.id, asset="BTCUSDT", side="LONG", entry=D("100"), stop_loss=D("90"), targets=[{"price":"120","close_percent":100.0}], status=UserTradeStatus.ACTIVATED, source_recommendation_id=r.id)
t.activated_at=datetime.now(timezone.utc); s.add(t); s.commit()
al = AlertService.__new__(AlertService)
inc = AlertService.build_trigger_data_from_orm(al, s.get(UserTrade,t.id)) if False else None
a = AlertService(lifecycle_service=MagicMock(), price_service=MagicMock(), repo=repo, strategy_engine=MagicMock())
inc = a.build_trigger_data_from_orm(s.get(UserTrade,t.id))
full = [d for d in repo.list_all_active_triggers_data(s) if d["item_type"]=="user_trade"][0]
k=("profit_stop_mode","profit_stop_price","break_even_after_profit_pct")
print("incremental (user_trade):", {x:inc.get(x) for x in k})
print("full rebuild (user_trade):", {x:full.get(x) for x in k})
incr = a.build_trigger_data_from_orm(s.get(Recommendation,r.id))
r2 = Recommendation(analyst_id=u.id, asset="ETHUSDT", side="LONG", entry=D("10"), stop_loss=D("9"), targets=[{"price":"12","close_percent":100.0}], market="Futures"); s.add(r2); s.commit()
inc2 = a.build_trigger_data_from_orm(s.get(Recommendation,r2.id))
full2 = [d for d in repo.list_all_active_triggers_data(s) if d["id"]==r2.id and d["item_type"]=="recommendation"][0]
print("rec without profit stop price, incremental:", repr(inc2["profit_stop_price"]), " full rebuild:", repr(full2["profit_stop_price"]))
