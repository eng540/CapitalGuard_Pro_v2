# F-44: a recommendation left is_shadow=True (what creation_service sets at create, flipped only by the background task) is excluded from the monitoring trigger list,
# while its outbox delivery row is still deliverable. Real repo, synthetic SQLite. Shows the consequence of a lost background task; does not simulate the crash itself.
import sys, os
from decimal import Decimal as D
sys.path.insert(0,'src')
os.environ.setdefault("DATABASE_URL","sqlite://"); os.environ.setdefault("TELEGRAM_BOT_TOKEN","123:fake"); os.environ.setdefault("ENV","test")
from capitalguard.infrastructure.db.models.base import Base
import capitalguard.application.services.lifecycle_service  # import order avoids a circular import
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from capitalguard.infrastructure.db.models import Recommendation, RecommendationStatusEnum, UserType, PublicationDelivery
from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository
eng=create_engine("sqlite://",connect_args={"check_same_thread":False},poolclass=StaticPool); Base.metadata.create_all(eng)
s=sessionmaker(bind=eng)(); u=UserRepository(s).find_or_create(telegram_id=111,first_name="A",user_type=UserType.ANALYST)
def mk(shadow):
    r=Recommendation(analyst_id=u.id,asset="BTCUSDT",side="LONG",entry=D("100"),stop_loss=D("90"),targets=[{"price":"120","close_percent":100.0}],status=RecommendationStatusEnum.PENDING,is_shadow=shadow); s.add(r); s.flush()
    s.add(PublicationDelivery(recommendation_id=r.id,telegram_channel_id=-1001,operation="CREATE",status="PENDING",idempotency_key=f"k{r.id}")); s.commit(); return r.id
a=mk(False); b=mk(True)
ids=[t.get('id') or t.get('rec_id') or t.get('recommendation_id') for t in RecommendationRepository().list_all_active_triggers_data(s)]
print("rec flipped (is_shadow=False) id",a,"| rec still shadow id",b)
print("monitoring trigger ids:",ids,"-> shadow rec monitored?", b in ids)
print("outbox rows deliverable (PENDING):", [(d.recommendation_id,d.status) for d in s.query(PublicationDelivery).all()])
