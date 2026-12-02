"""Web command market-price paths must never consult CoinGecko.

activate_continuum_user_trade, close_user_trade and partial_close_user_trade
fetch the venue (Futures) price with force_refresh=True, allow_coingecko=False
and fail closed when no venue price exists — even when a CoinGecko price would
have been available.

Mutation targets: passing allow_coingecko positionally (binds force_refresh on
the real signature), dropping force_refresh=True, or flipping allow_coingecko
back to True. The fake's signature is bound to the real
PriceService.get_cached_price so a signature drift breaks these tests loudly.
"""
import inspect
from decimal import Decimal

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from capitalguard.application.services.price_service import PriceService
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
    """Signature mirrors PriceService.get_cached_price EXACTLY (checked below).
    Returns the CG price ONLY when the caller allows CoinGecko."""

    def __init__(self, venue_price=None, cg_price=999.0):
        self.venue_price = venue_price
        self.cg_price = cg_price
        self.calls = []

    async def get_cached_price(self, symbol, market, force_refresh=False, allow_coingecko=True):
        self.calls.append(
            dict(symbol=symbol, market=market,
                 force_refresh=force_refresh, allow_coingecko=allow_coingecko)
        )
        if self.venue_price is not None:
            return self.venue_price
        return self.cg_price if allow_coingecko else None


def test_fake_signature_matches_real_get_cached_price():
    real = inspect.signature(PriceService.get_cached_price)
    fake = inspect.signature(_RecordingPriceService.get_cached_price)
    assert list(real.parameters) == list(fake.parameters)
    for name, p in real.parameters.items():
        assert fake.parameters[name].default == p.default, name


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


_EXPECTED_CALL = dict(symbol="BTCUSDT", market="Futures",
                      force_refresh=True, allow_coingecko=False)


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
    assert ps.calls == [_EXPECTED_CALL]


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
    assert ps.calls == [_EXPECTED_CALL]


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
    assert ps.calls == [_EXPECTED_CALL]
