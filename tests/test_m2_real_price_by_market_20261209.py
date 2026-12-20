"""v4.1 M2 acceptance 'a Spot trade is not measured by a Futures price', with the REAL PriceService and the REAL WebCommandService.
The earlier test (test_spot_user_trade_price_market_20261208) stubbed the price source and asserted only the market argument.
Here the only stub is the network call (BinancePricing.get_price), which answers a different price for Spot and Futures; the
price that reaches the lifecycle writer is the price of the trade's own market. The writer is a recorder (declared limit)."""
from decimal import Decimal
from types import SimpleNamespace

import pytest

from capitalguard.application.services import price_service as ps
from capitalguard.application.services.price_service import PriceService
from capitalguard.application.services.web_command_service import WebCommandService
from capitalguard.infrastructure.db.models import UserTrade, UserTradeStatus
from tests.test_spot_user_trade_price_market_20261208 import _trade

SPOT_PRICE, FUTURES_PRICE = 100.0, 200.0


@pytest.fixture()
def two_prices(monkeypatch):
    calls = []

    async def fake_get_price(symbol, is_spot):          # the only network boundary
        calls.append(("Spot" if is_spot else "Futures"))
        return SPOT_PRICE if is_spot else FUTURES_PRICE
    monkeypatch.setattr(ps.BinancePricing, "get_price", staticmethod(fake_get_price))
    monkeypatch.setenv("MARKET_DATA_PROVIDER", "binance")
    ps.price_cache.clear() if hasattr(ps.price_cache, "clear") else None
    return calls


def _recorder():
    got = {}

    async def close(actor, trade_id, price, session, **_kw):
        got["price"] = price
        row = session.get(UserTrade, trade_id)
        row.status = UserTradeStatus.CLOSED
        row.close_price = price
        return row
    return got, SimpleNamespace(close_user_trade_async=close)


@pytest.mark.asyncio
@pytest.mark.parametrize("n,market,expected", [(1, "Spot", SPOT_PRICE), (2, "Futures", FUTURES_PRICE), (3, None, FUTURES_PRICE)])
async def test_a_close_is_priced_by_the_trades_own_market(db_session, two_prices, n, market, expected):
    t = _trade(db_session, 98300 + n, f"USR-9830{n}/T-0001", UserTradeStatus.ACTIVATED, market)
    got, life = _recorder()
    await WebCommandService().close_user_trade(db_session, actor_telegram_id=98300 + n, public_ref=t.public_ref,
                                               idempotency_key=f"real-price-{n}", lifecycle_service=life, price_service=PriceService())
    assert got["price"] == Decimal(str(expected))
    assert two_prices == ["Spot" if market == "Spot" else "Futures"]
