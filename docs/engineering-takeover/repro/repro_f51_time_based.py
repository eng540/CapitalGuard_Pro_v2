# Synthetic: real StrategyEngine._evaluate_single_locked, TIME_BASED mode, LONG, price crashes below threshold after the timer.
from decimal import Decimal as D
from capitalguard.application.strategy.engine import StrategyEngine
import inspect
e = StrategyEngine.__new__(StrategyEngine)
try:
    StrategyEngine.__init__(e, config={})
except Exception as ex:
    print('init fallback', type(ex).__name__, ex); e.config={}; e.engine_version='x'; e._state={}; e._locks={}; e._hooks={}
rec = {'id':7,'status':'ACTIVE','side':'LONG','entry':D('100'),'stop_loss':D('90'),'profit_stop_active':True,
       'profit_stop_mode':'TIME_BASED','time_based_close_after_seconds':10,'time_based_close_threshold':D('95')}
try:
    from capitalguard.domain.protection_policy import ProtectionPolicy
    ProtectionPolicy.from_record(rec).validate(); print('policy valid')
except Exception as ex:
    print('policy rejects TIME_BASED:', type(ex).__name__, ex)
st_ts = 1000
acts = e._evaluate_single_locked(rec, D('101'), D('100'), D('100'), st_ts)
acts = e._evaluate_single_locked(rec, D('90'), D('80'), D('85'), st_ts+60)   # crash to 80, after 60 s
print('actions after crash:', acts)
print('state lowest/highest:', e._state[7].lowest, e._state[7].highest)
