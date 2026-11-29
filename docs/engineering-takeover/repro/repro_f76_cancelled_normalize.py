import sys; sys.path.insert(0,'src')
import logging; logging.basicConfig(level=logging.WARNING)
import capitalguard.application.services
from capitalguard.infrastructure.db.repository import RecommendationRepository as R, UserTradeStatusEnum as E
print("enum members:", [m.name for m in E])
print("normalize('CANCELLED') ->", R.normalize_user_trade_status("CANCELLED"))
print("normalize(E.CANCELLED) ->", R.normalize_user_trade_status(E.CANCELLED) if hasattr(E,"CANCELLED") else "n/a")
# End to end through the ORM and the entity mapper (synthetic SQLite)
import os
os.environ.setdefault("DATABASE_URL","sqlite://"); os.environ.setdefault("TELEGRAM_BOT_TOKEN","123:fake"); os.environ.setdefault("ENV","test")
from decimal import Decimal as D
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from capitalguard.infrastructure.db.models.base import Base
from capitalguard.infrastructure.db.models import UserTrade
from capitalguard.infrastructure.db.repository import UserRepository
eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool); Base.metadata.create_all(eng)
s = sessionmaker(bind=eng)()
u = UserRepository(s).find_or_create(telegram_id=777004, first_name="F76"); s.flush()
t = UserTrade(user_id=u.id, asset="BTCUSDT", side="LONG", entry=D("100"), stop_loss=D("90"), targets=[{"price":"120","close_percent":100.0}], status=E.CANCELLED)
s.add(t); s.commit(); s.refresh(t)
ent = R._to_entity_from_user_trade(t)
print("ORM status:", t.status, "| entity.status:", ent.status, "| orm_status_value:", ent.orm_status_value)
