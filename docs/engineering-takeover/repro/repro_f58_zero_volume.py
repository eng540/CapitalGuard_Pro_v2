# LOCAL MOCK ONLY: no network. Patches requests.get inside binance_client.
from datetime import datetime, timezone
from unittest import mock
from capitalguard.infrastructure.market import binance_client as bc
t0=1700000000000
rows=[[t0,"100","101","99","100.5","12.5"],[t0+60000,"100.5","100.5","100.5","100.5","0"]]
class R:
    status_code=200; headers={}; text=""
    def raise_for_status(self): pass
    def json(self): return rows
with mock.patch.object(bc.requests,"get",return_value=R()):
    try:
        out=bc.BinanceClient().get_historical_ohlcv(symbol="BTCUSDT",interval="1m",
          start=datetime.fromtimestamp(t0/1000,timezone.utc),end=datetime.fromtimestamp((t0+120000)/1000,timezone.utc),market="FUTURES")
        print("OK",len(out))
    except Exception as e: print("RAISED:",type(e).__name__,e)
