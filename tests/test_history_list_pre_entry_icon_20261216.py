"""History-list icon: pre-entry terminations show 🚫, genuinely closed trades keep 🏁.

Same guarded rule as the card (ui_texts._terminated_before_entry): a CLOSED row with an old
INVALIDATED/PENDING_CANCELLED event PLUS activation/close evidence is a real closed trade.
"""
from decimal import Decimal
from types import SimpleNamespace

import pytest

from capitalguard.interfaces.telegram.keyboards import build_open_recs_keyboard


class _Prices:
    async def get_cached_price(self, *a, **k):
        return None


def _closed_rec(n, events, exit_price=None, pnl=None):
    return SimpleNamespace(
        is_user_trade=False, id=n, asset="BTCUSDT", side="LONG", market="Futures",
        status=SimpleNamespace(value="CLOSED"), events=list(events),
        entry=Decimal("100"), stop_loss=Decimal("90"),
        targets=SimpleNamespace(values=[{"price": "110", "close_percent": 100}]),
        final_pnl_percentage=pnl, exit_price=exit_price, pnl_basis=None,
        record_id=n, display_ref=f"#R-{n:05d}", public_ref=None, source_type="ANALYST_RECOMMENDATION",
        channel_codes=None, channel_code=None, unified_status="CLOSED", notes="",
    )


def _button_texts(markup):
    return [b.text for row in markup.inline_keyboard for b in row]


@pytest.mark.asyncio
async def test_pre_entry_termination_shows_cancelled_icon_in_history():
    rec = _closed_rec(30, [SimpleNamespace(event_type="INVALIDATED")])
    markup = await build_open_recs_keyboard([rec], current_page=1, list_type="history", price_service=_Prices())
    texts = _button_texts(markup)
    assert any(t.startswith("🚫") for t in texts), texts
    assert not any(t.startswith("🏁") for t in texts), texts


@pytest.mark.asyncio
async def test_genuinely_closed_trade_keeps_closed_icon_even_with_an_old_invalidation_event():
    rec = _closed_rec(31, [
        SimpleNamespace(event_type="INVALIDATED"),
        SimpleNamespace(event_type="ACTIVATED"),
        SimpleNamespace(event_type="FINAL_CLOSE", event_data={"price": 90.0, "reason": "SL_HIT", "mode": "LEGACY"}),
    ], exit_price=Decimal("90"), pnl=Decimal("-10"))
    markup = await build_open_recs_keyboard([rec], current_page=1, list_type="history", price_service=_Prices())
    texts = _button_texts(markup)
    assert any(t.startswith("🏁") for t in texts), texts
    assert not any(t.startswith("🚫") for t in texts), texts
