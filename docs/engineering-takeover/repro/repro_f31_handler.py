# F-31 handler path: real handle_partial_close_fixed, mocked services, no network/DB.
import asyncio, sys, os
from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
sys.path.insert(0,'src')
os.environ.setdefault("DATABASE_URL","sqlite://"); os.environ.setdefault("TELEGRAM_BOT_TOKEN","123:fake"); os.environ.setdefault("ENV","test")
from capitalguard.infrastructure.db.models.base import Base  # import order avoids a circular import
from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.interfaces.telegram import management_handlers as mh
from capitalguard.interfaces.telegram.schemas import TypedCallback
from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.application.services.price_service import PriceService
life = MagicMock(spec=LifecycleService); life.repo = MagicMock(); life.repo.get.return_value = SimpleNamespace(asset="BTCUSDT", market="Futures")
life.partial_close_async = AsyncMock(); life.close_recommendation_async = AsyncMock()
price = MagicMock(spec=PriceService); price.get_cached_price = AsyncMock(return_value=None)  # price fetch failed
ctx = SimpleNamespace(bot_data={'services': {'lifecycle_service': life, 'price_service': price}})
q = SimpleNamespace(answer=AsyncMock()); upd = SimpleNamespace(callback_query=q)
user = SimpleNamespace(telegram_user_id=1)
cls = [c for c in vars(mh).values() if isinstance(c,type) and hasattr(c,'handle_partial_close_fixed')][0]
mh.PortfolioController = MagicMock(); mh.PortfolioController.show_position = AsyncMock()
asyncio.run(cls.handle_partial_close_fixed(upd, ctx, MagicMock(), user, TypedCallback("pos","pc",["5","50"])))
print("partial_close_async call args:", life.partial_close_async.call_args.args)
