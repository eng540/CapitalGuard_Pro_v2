# F-42: LifecycleService mutators take user_id but several never check ownership. Real LifecycleService + real repo, synthetic SQLite, mocked notifier. No Telegram, no production.
import asyncio, sys, os
from decimal import Decimal as D
from unittest.mock import AsyncMock, MagicMock
sys.path.insert(0,'src')
os.environ.setdefault("DATABASE_URL","sqlite://"); os.environ.setdefault("TELEGRAM_BOT_TOKEN","123:fake"); os.environ.setdefault("ENV","test")
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from capitalguard.infrastructure.db.models.base import Base
from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.infrastructure.db.models import Recommendation, RecommendationStatusEnum
from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository
from capitalguard.infrastructure.db.models import UserType
eng=create_engine("sqlite://",connect_args={"check_same_thread":False},poolclass=StaticPool); Base.metadata.create_all(eng)
s=sessionmaker(bind=eng)()
ur=UserRepository(s)
owner=ur.find_or_create(telegram_id=111,first_name="OWNER-ANALYST",user_type=UserType.ANALYST)
other=ur.find_or_create(telegram_id=222,first_name="OTHER-TRADER")
svc=LifecycleService(repo=RecommendationRepository(),notifier=MagicMock())
for n in ("notify_reply","notify_card_update","_commit_and_dispatch"): setattr(svc,n,AsyncMock())
def mk(status):
    r=Recommendation(analyst_id=owner.id,asset="BTCUSDT",side="LONG",entry=D("100"),stop_loss=D("90"),targets=[{"price":"120","close_percent":100.0}],status=status)
    s.add(r); s.commit(); return r.id
async def attempt(label, coro):
    try: await coro; r="ALLOWED (no ownership error)"
    except Exception as e: r=f"REJECTED: {e}"
    print(f"{label:46s} -> {r}")
async def main():
    a=mk(RecommendationStatusEnum.ACTIVE); p=mk(RecommendationStatusEnum.PENDING)
    ou, ot = str(owner.telegram_user_id), str(other.telegram_user_id)
    print("owner tg=111 (ANALYST); caller tg=222 (TRADER, not the owner)\n")
    await attempt("close_recommendation_async  by non-owner", svc.close_recommendation_async(a,ot,D("105"),s,"MANUAL"))
    s.rollback()
    await attempt("partial_close_async         by non-owner", svc.partial_close_async(a,ot,D("50"),D("105"),s,"MANUAL"))
    s.rollback()
    await attempt("update_sl_for_user_async    by non-owner", svc.update_sl_for_user_async(a,ot,D("95"),s))
    s.expire_all(); print("   stop_loss now:", s.get(Recommendation,a).stop_loss)
    await attempt("move_sl_to_breakeven_async  (no user arg)", svc.move_sl_to_breakeven_async(a,s))
    s.expire_all(); print("   stop_loss now:", s.get(Recommendation,a).stop_loss)
    a2=mk(RecommendationStatusEnum.ACTIVE); a3=mk(RecommendationStatusEnum.ACTIVE)  # fresh rows so SL validation passes
    await attempt("update_targets_for_user_async by non-owner", svc.update_targets_for_user_async(a2,ot,[{"price":D("130"),"close_percent":100.0}],s))
    await attempt("update_entry_and_notes_async by non-owner", svc.update_entry_and_notes_async(p,ot,new_entry=D("101"),new_notes="x",db_session=s))
    s.expire_all(); r=s.get(Recommendation,p); print("   pending entry/notes now:", r.entry, r.notes)
    await attempt("set_exit_strategy_async     by non-owner", svc.set_exit_strategy_async(a3,ot,"FIXED",price=D("110"),active=True,session=s))
    s.expire_all(); print("   a2 targets now:", s.get(Recommendation,a2).targets); 
asyncio.run(main())
