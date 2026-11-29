# F-32 handler-level, ISOLATED PAYLOAD: feeds a hand-built callback payload to the app's real ActionRouter/handle_text_input as a NON-owner active user.
# Shows APPLICATION-SIDE validation only. It does NOT show that Telegram would deliver such a payload. Real LifecycleService+repo, synthetic SQLite, mocked bot/notifier/price. No network.
import asyncio, sys, os
from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
sys.path.insert(0,'src')
os.environ.setdefault("DATABASE_URL","sqlite://"); os.environ.setdefault("TELEGRAM_BOT_TOKEN","123:fake"); os.environ.setdefault("ENV","test")
from capitalguard.infrastructure.db.models.base import Base
from capitalguard.application.services.lifecycle_service import LifecycleService
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from capitalguard.infrastructure.db.models import Recommendation, RecommendationStatusEnum, UserType
from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository
from capitalguard.interfaces.telegram import management_handlers as mh
eng=create_engine("sqlite://",connect_args={"check_same_thread":False},poolclass=StaticPool); Base.metadata.create_all(eng)
s=sessionmaker(bind=eng)(); ur=UserRepository(s)
owner=ur.find_or_create(telegram_id=111,first_name="OWNER",user_type=UserType.ANALYST); other=ur.find_or_create(telegram_id=222,first_name="OTHER"); other.is_active=True; s.commit()
life=LifecycleService(repo=RecommendationRepository(),notifier=MagicMock())
for n in ("notify_reply","notify_card_update","_commit_and_dispatch"): setattr(life,n,AsyncMock())
from capitalguard.application.services.price_service import PriceService
price=MagicMock(spec=PriceService); price.get_cached_price=AsyncMock(return_value=D("105"))
ctx=SimpleNamespace(bot_data={'services':{'lifecycle_service':life,'price_service':price}},user_data={},bot=MagicMock(username="fake_bot",edit_message_text=AsyncMock()))
mh.PortfolioController.show_position=AsyncMock()   # UI redraw irrelevant here
def rec(): 
    r=Recommendation(analyst_id=owner.id,asset="BTCUSDT",side="LONG",entry=D("100"),stop_loss=D("90"),targets=[{"price":"120","close_percent":100.0}],status=RecommendationStatusEnum.ACTIVE); s.add(r); s.commit(); return r.id
def cb(data): 
    q=SimpleNamespace(data=data,answer=AsyncMock(),message=SimpleNamespace(chat=SimpleNamespace(type="private"),chat_id=222,message_id=1))
    return SimpleNamespace(callback_query=q), q
async def main():
    r1=rec(); u,q=cb(f"rec:move_to_be:{r1}")
    await mh.ActionRouter.dispatch(u,ctx,s,other); s.expire_all()
    print("payload rec:move_to_be:<id> as non-owner ->", [c.args[0] for c in q.answer.call_args_list], "| SL now", s.get(Recommendation,r1).stop_loss)
    r2=rec(); u,q=cb(f"rec:close_market:{r2}")
    await mh.ActionRouter.dispatch(u,ctx,s,other); s.expire_all()
    print("payload rec:close_market:<id> as non-owner ->", [str(c.args[0])[:40] for c in q.answer.call_args_list], "| status", s.get(Recommendation,r2).status.name)
    r3=rec(); u,q=cb(f"rec:edit_sl:{r3}")
    await mh.ActionRouter.dispatch(u,ctx,s,other)   # stores input state for rec r3, no owner check
    msg=SimpleNamespace(text="95",reply_text=AsyncMock()); upd=SimpleNamespace(message=msg)
    await mh.PortfolioController.handle_text_input(upd,ctx,s,other); s.expire_all()
    print("payload rec:edit_sl:<id> then text '95' as non-owner ->", [c.args[0] for c in msg.reply_text.call_args_list], "| SL now", s.get(Recommendation,r3).stop_loss)
asyncio.run(main())
