# F-83: build_open_recs_keyboard (pure async, fake price service, no DB/Telegram)
import asyncio
import capitalguard.application.services
from types import SimpleNamespace as NS
from capitalguard.interfaces.telegram import keyboards as k
class PS:
    async def get_cached_price(self, asset, market):
        return {"Spot": 100.0, "Futures": 200.0}[market]
mk = lambda i, m: NS(id=i, asset="BTCUSDT", market=m, side="LONG", entry=100, stop_loss=90, status="ACTIVE",
                     is_user_trade=False, public_ref=None, source_type="", channel_codes=[], unified_status="ACTIVE")
async def main():
    kb = await k.build_open_recs_keyboard([mk(1,"Spot"), mk(2,"Futures")], 1, PS(), "activated")
    for row in kb.inline_keyboard:
        for b in row:
            if b.text.startswith("━"): continue
            print(repr(b.text), len(b.text))
asyncio.run(main())

# Part B: card with public_ref and a channel code (typical analyst card) is cut at 60 chars
async def partB():
    it = mk(7, "Futures"); it.public_ref = "REC-2026-000123"; it.channel_codes = ["CH-ALPHA"]
    kb = await k.build_open_recs_keyboard([it], 1, PS(), "activated")
    print("B:", [repr(b.text) for r in kb.inline_keyboard for b in r if not b.text.startswith("━")][0])
asyncio.run(partB())
