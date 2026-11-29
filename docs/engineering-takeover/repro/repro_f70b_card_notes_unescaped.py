# F-70 addendum: ui_texts.build_trade_card_text puts rec.notes into the HTML card unescaped. Pure render, no network.
import sys, asyncio, html.parser; sys.path.insert(0,'src')
import capitalguard.application.services
from decimal import Decimal as D
from capitalguard.domain.entities import Recommendation, RecommendationStatus
from capitalguard.domain.value_objects import Symbol, Price, Targets, Side
from capitalguard.interfaces.telegram import ui_texts
rec = Recommendation(asset=Symbol("BTCUSDT"), side=Side("LONG"), entry=Price(D("100")), stop_loss=Price(D("90")),
    targets=Targets([{"price": D("120"), "close_percent": 100.0}]), notes="watch <b>this level & <i>that", id=1)
rec.status = RecommendationStatus.PENDING
async def _no_price(*a, **k): return None
ui_texts.get_live_price = _no_price
async def main():
    try:
        text = await ui_texts.build_trade_card_text(rec, "mybot")
    except Exception as e:
        print("builder raised:", type(e).__name__, e); return
    for line in text.splitlines():
        if "watch" in line: print("card line:", repr(line))
asyncio.run(main())
