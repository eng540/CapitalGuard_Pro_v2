# Synthetic: real StrategyEngine._handle_trailing_stop with the same raw value on assets of different price.
from decimal import Decimal
from capitalguard.application.strategy.engine import StrategyEngine, _EngineStateItem
e = StrategyEngine.__new__(StrategyEngine)
e.config = {}; e.engine_version = 'x'
def run(asset_price, tv):
    st = _EngineStateItem(1, Decimal(asset_price)); st.highest = Decimal(asset_price)
    rec = {'id':1,'side':'LONG','stop_loss':Decimal('1'),'profit_stop_trailing_value':Decimal(tv)}
    a = e._handle_trailing_stop(rec, st)
    print(f'price={asset_price} trailing_value={tv} ->', a.new_sl if a else None, f'(distance {Decimal(asset_price)-a.new_sl if a else None})')
run('60000','8')     # user may mean $8 distance; engine uses 8% = $4800
run('60000','50')    # >10 -> absolute $50
run('2','0.5')       # user may mean $0.5; engine uses 0.5% = $0.01
