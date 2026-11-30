"""Web command market-price paths must never consult CoinGecko.

activate_continuum_user_trade, close_user_trade and partial_close_user_trade
fetch the venue (Futures) price with allow_coingecko=False and fail closed when
no venue price exists — even when a CoinGecko price would have been available.
Mutation target: any of the three call sites flipping back to the default
allow_coingecko=True must fail these tests (the fake would then return the CG
price and no WebCommandError would be raised).
"""
from decimal import Decimal

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from capitalguard.application.services.web_command_service import (
    WebCommandError,
    WebCommandService,
)
from capitalguard.infrastructure.db.models import (
    Base,
    User,
    UserTrade,
    UserTradeStatusEnum,
)

pytestmark = pytest.mark.asyncio


class _RecordingPriceService:
    """Returns the CG price ONLY when the caller asks for CoinGecko."""

    def __init__(self, venue_price=None, cg_price=999.0):
        self.venue_price = venue_price
        self.cg_price = cg_price
        self.calls = []

    async def get_cached_price(self, asset, market, allow_coingecko=True):
        self.calls.append((asset, market, allow_coingecko))
        if self.venue_price is not None:
            return self.venue_price
        return self.cg_price if allow_coingecko else None


def _session_with_trade(status, source_type=None):
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine)()
    u = User(telegram_user_id=4242, user_type="TRADER", is_active=True)
    s.add(u)
    s.flush()
    t = UserTrade(
        user_id=u.id,
        asset="BTCUSDT",
        side="LONG",
        entry=Decimal("100"),
        stop_loss=Decimal("90"),
        targets=[],
        status=status,
        public_ref="TRD-VENUE-STRICT-0001",
        open_size_percent=Decimal("100"),
        source_type=source_type,
    )
    s.add(t)
    s.commit()
    return s, t


async def test_activate_uses_venue_price_only_and_fails_closed():
    s, t = _session_with_trade(UserTradeStatusEnum.PENDING_ACTIVATION, "CONTINUUM_HANDOFF")
    ps = _RecordingPriceService(venue_price=None, cg_price=999.0)
    with pytest.raises(WebCommandError, match="Trusted market price is unavailable"):
        await WebCommandService().activate_continuum_user_trade(
            s,
            actor_telegram_id=4242,
            public_ref=t.public_ref,
            idempotency_key="idem-activate-0001",
            lifecycle_service=object(),
            price_service=ps,
        )
    assert ps.calls == [("BTCUSDT", "Futures", False)]


async def test_close_uses_venue_price_only_and_fails_closed():
    s, t = _session_with_trade(UserTradeStatusEnum.ACTIVATED)
    ps = _RecordingPriceService(venue_price=None, cg_price=999.0)
    with pytest.raises(WebCommandError, match="Trusted market price is unavailable"):
        await WebCommandService().close_user_trade(
            s,
            actor_telegram_id=4242,
            public_ref=t.public_ref,
            idempotency_key="idem-close-0001",
            lifecycle_service=object(),
            price_service=ps,
        )
    assert ps.calls == [("BTCUSDT", "Futures", False)]


async def test_partial_close_uses_venue_price_only_and_fails_closed():
    s, t = _session_with_trade(UserTradeStatusEnum.ACTIVATED)
    ps = _RecordingPriceService(venue_price=None, cg_price=999.0)
    with pytest.raises(WebCommandError, match="Trusted market price is unavailable"):
        await WebCommandService().partial_close_user_trade(
            s,
            actor_telegram_id=4242,
            public_ref=t.public_ref,
            close_percent=Decimal("50"),
            idempotency_key="idem-partial-0001",
            lifecycle_service=object(),
            price_service=ps,
        )
    assert ps.calls == [("BTCUSDT", "Futures", False)]
