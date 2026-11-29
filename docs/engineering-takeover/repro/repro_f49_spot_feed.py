# Static-key repro (synthetic, no network): shows the key a PriceStreamer tick gets vs the key a Spot trigger is stored under.
import re
src = open('src/capitalguard/infrastructure/sched/price_streamer.py').read()
ws = open('src/capitalguard/infrastructure/market/ws_client.py').read()
print('tick market literal in _handle_price:', re.findall(r'"market":\s*"(\w+)"', src))
print('WS BASE:', re.findall(r'BASE\s*=\s*"([^"]+)"', ws))
tick_key = 'BTCUSDT:' + re.findall(r'"market":\s*"(\w+)"', src)[0]
spot_trigger_key = 'BTCUSDT:Spot'   # creation_service._validate_market_and_side returns "Spot"
print('tick key        :', tick_key)
print('Spot trigger key:', spot_trigger_key, '-> receives ticks:', tick_key == spot_trigger_key)
