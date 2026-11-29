# Synthetic, no network: real AlertService._apply_new_index + real PriceStreamer._safety_sweep_loop with a fake WS client.
import asyncio
from capitalguard.application.services.alert_service import AlertService
import capitalguard.infrastructure.sched.price_streamer as ps

class FakeEngine:
    def clear_all_states(self): pass
    def initialize_state_for_recommendation(self, t): pass
class FakeClient:
    def __init__(self): self.calls=[]
    async def update_subscriptions(self, syms): self.calls.append(sorted(syms))

a = AlertService.__new__(AlertService)
a.strategy_engine = FakeEngine()
a.active_triggers = {'BTCUSDT:Futures':[{'id':1,'item_type':'recommendation'}]}      # loaded at start
s = ps.PriceStreamer.__new__(ps.PriceStreamer)
s._running = True
s.client = FakeClient()
s._subscribed_symbols = {'BTCUSDT'}
s.set_active_triggers_ref(a.active_triggers)                                         # the wiring done at start (alert_service L174-175)
# 10-minute index sync: rebuilds the dict and REBINDS the attribute
a._apply_new_index({'BTCUSDT:Futures':[{'id':1,'item_type':'recommendation'}]})
print('streamer ref is still the live dict?', s.active_triggers_ref is a.active_triggers)
# a new recommendation on ETHUSDT is added AFTER the rebuild (add_trigger_data does setdefault on self.active_triggers)
a.active_triggers.setdefault('ETHUSDT:Futures', []).append({'id':2,'item_type':'recommendation'})
s._subscribed_symbols = {'BTCUSDT','ETHUSDT'}      # Pub/Sub had subscribed ETHUSDT
ps.SAFETY_SWEEP_INTERVAL = 0
async def one_sweep():
    task = asyncio.create_task(s._safety_sweep_loop())
    await asyncio.sleep(0.05); s._running = False; task.cancel()
    try: await task
    except BaseException: pass
asyncio.run(one_sweep())
print('subscriptions set by the sweep:', s.client.calls[:1], '-> ETHUSDT dropped although it has an active trigger:', 'ETHUSDT' not in (s.client.calls[0] if s.client.calls else []))
