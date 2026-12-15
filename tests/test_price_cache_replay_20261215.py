"""Historical replay is not a live price observation."""
from unittest.mock import AsyncMock

from tests.test_feed_provenance import _run_router, _svc, pytestmark  # noqa: F401


async def test_replay_does_not_replace_a_live_quote_before_cache_flush():
    svc = _svc()
    svc._dispatch_to_symbol = AsyncMock()
    await _run_router(svc, [
        {'symbol': 'BTCUSDT', 'market': 'Futures', 'close': 104, 'replay': False},
        {'symbol': 'BTCUSDT', 'market': 'Futures', 'close': 88, 'replay': True},
    ], drain_workers=False)
    assert svc._price_cache_pending == {'price:FUTURES:BTCUSDT': 104.0}
    assert svc._dispatch_to_symbol.await_count == 1
    assert svc._dispatch_to_symbol.await_args.args[1]['replay'] is True


async def test_replay_only_cannot_populate_live_price_cache():
    svc = _svc()
    svc._dispatch_to_symbol = AsyncMock()
    await _run_router(svc, [{'symbol': 'BTCUSDT', 'market': 'Spot', 'close': 88, 'replay': True}], drain_workers=False)
    assert svc._price_cache_pending == {}
    svc._dispatch_to_symbol.assert_awaited_once()
