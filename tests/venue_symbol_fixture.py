from capitalguard.application.services.market_data_service import MarketDataService


def fixture_venue_catalog(*, spot=('BTCUSDT',), futures=('BTCUSDT',)):
    """Explicit synthetic venue state for isolated Web tests; never contact a provider."""
    service = MarketDataService()
    service.provider = 'binance'
    service._venue_trading_symbols = {('binance', 'SPOT'): frozenset(spot), ('binance', 'FUTURES'): frozenset(futures)}
    return service
