from capitalguard.application.services.price_service import PriceService
p = PriceService()
for s in ['BTC','ETH','SOL','DOGE','BTCUSDT','ETHBTC','ARB','WBTC','usdc']:
    print(s, '->', p._normalize_symbol(s))
