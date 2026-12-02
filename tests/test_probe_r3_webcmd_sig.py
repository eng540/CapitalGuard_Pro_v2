"""r3 probe: web_command_service call sites against a fake using the REAL
PriceService.get_cached_price signature (symbol, market, force_refresh=False,
allow_coingecko=True). Required behaviour: with only a CoinGecko price
available, activation must fail closed with WebCommandError."""
from decimal import Decimal
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from capitalguard.application.services.web_command_service import (
    WebCommandError, WebCommandService,
)
from capitalguard.infrastructure.db.models import Base, User, UserTrade, UserTradeStatusEnum

pytestmark = pytest.mark.asyncio

class _RealSigPriceService:
    def __init__(self):
        self.calls = []
    async def get_cached_price(self, symbol, market, force_refresh=False, allow_coingecko=True):
        self.calls.append(dict(symbol=symbol, market=market,
                               force_refresh=force_refresh, allow_coingecko=allow_coingecko))
        return 999.0 if allow_coingecko else None  # only CG has a price

class _RecordingLifecycle:
    def __init__(self):
        self.activated_with = []
    async def activate_pending_user_trade_async(self, *a, **k):
        self.activated_with.append((a, k))
        return None

def _session_with_trade():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine)()
    u = User(telegram_user_id=4242, user_type="TRADER", is_active=True)
    s.add(u); s.flush()
    t = UserTrade(user_id=u.id, asset="BTCUSDT", side="LONG", entry=Decimal("100"),
                  stop_loss=Decimal("90"), targets=[], status=UserTradeStatusEnum.PENDING_ACTIVATION,
                  public_ref="TRD-PROBE-R3-0001", open_size_percent=Decimal("100"),
                  source_type="CONTINUUM_HANDOFF")
    s.add(t); s.commit()
    return s, t

async def test_activate_rejects_coingecko_only_price():
    s, t = _session_with_trade()
    ps, lc = _RealSigPriceService(), _RecordingLifecycle()
    with pytest.raises(WebCommandError):
        await WebCommandService().activate_continuum_user_trade(
            s, actor_telegram_id=4242, public_ref=t.public_ref,
            idempotency_key="idem-probe-r3-0001",
            lifecycle_service=lc, price_service=ps)
    assert lc.activated_with == [], "activation proceeded on a CoinGecko price"
    assert ps.calls and all(c["allow_coingecko"] is False for c in ps.calls)
