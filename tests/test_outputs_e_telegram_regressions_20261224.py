"""Outputs E Telegram regressions: list-card budget and /log role contract.

The card ordering must never push the next target behind truncation, an
unnamed channel keeps its Arabic label without leaking an internal code,
a long named channel is shortened instead of the financial fields, PnL
stays on the card, and /log is advertised to a trader or the owner only.
"""
from types import SimpleNamespace as NS

import pytest

from capitalguard.config import settings
from capitalguard.interfaces.telegram import role_menu
from capitalguard.interfaces.telegram.keyboards import build_open_recs_keyboard


class _Prices:
    async def get_cached_price(self, asset, market):
        return 47700.0


def _item(**over):
    base = dict(
        id=1, asset="BTCUSDT", side="LONG", market="Futures", entry="47000",
        exit_price="47800", final_pnl_percentage=1.7, pnl_basis=None,
        stop_loss="46500", unified_status="ACTIVE",
        source_type="ANALYST_RECOMMENDATION",
        channel_title="قناتي", channel_name=None,
        channel_code="CH-000123", channel_codes=["CH-000123"],
        channel_id=-1001234567890,
        display_ref=None, public_ref="CG-1",
        targets=[{"price": "47800", "close_percent": "50"}],
        is_user_trade=False, plan_monitor_link_only=False,
    )
    base.update(over)
    return NS(**base)


def _card(kb):
    texts = [b.text for row in kb.inline_keyboard for b in row]
    return next(t for t in texts if "BTCUSDT" in t)


@pytest.mark.asyncio
@pytest.mark.parametrize("list_type", ["activated", "watchlist", "history"])
async def test_unnamed_channel_label_status_stop_next_and_pnl_inside_card(list_type):
    item = _item(channel_title=None, channel_name="   ",
                 unified_status="CLOSED" if list_type == "history" else "ACTIVE")
    card = _card(await build_open_recs_keyboard([item], 1, _Prices(), list_type))
    assert "قناة غير مسماة" in card
    assert "CH-000123" not in card and "-1001234567890" not in card
    assert "الحالة:" in card and "وقف الخسارة: 46500" in card
    assert "الهدف التالي: 47800" in card
    assert "المرجع: CG-1" in card
    if list_type == "activated":
        assert "العائد: +1.49%" in card and "الدخول: 47000" in card
    elif list_type == "history":
        assert "العائد: +1.70%" in card
        assert "الدخول: 47000" in card and "الخروج: 47800" in card
    else:
        assert "السعر الحالي: 47700" in card and "الدخول: 47000" in card


@pytest.mark.asyncio
async def test_long_named_channel_shortened_not_financial_fields():
    long_title = "قناة التداول اليومي للعملات الرقمية والتحليل الفني " * 6
    card = _card(await build_open_recs_keyboard(
        [_item(channel_title=long_title)], 1, _Prices(), "activated"))
    assert len(card) <= 200
    assert "القناة: قناة التداول اليومي" in card and "…" in card
    assert "CH-000123" not in card
    # The fields the old ordering pushed past the 140 cut all survive,
    # and the next target is inside the first 140 characters.
    assert card.index("الهدف التالي: 47800") < 140
    assert "الحالة: مفعّلة" in card and "وقف الخسارة: 46500" in card
    assert "العائد: +1.49%" in card and "الدخول: 47000" in card
    assert "المرجع: CG-1" in card


@pytest.mark.asyncio
async def test_history_pnl_basis_and_channel_stay_on_card():
    item = _item(pnl_basis="EXITS_INCOMPLETE", unified_status="CLOSED")
    card = _card(await build_open_recs_keyboard([item], 1, _Prices(), "history"))
    assert "العائد (بيانات جزئية): +1.70%" in card
    assert "القناة: قناتي" in card
    assert "الحالة: مغلقة" in card and "الهدف التالي: 47800" in card


@pytest.mark.parametrize("uid,role,expected", [
    (777, "TRADER", True),    # non-owner trader
    (777, "ANALYST", False),  # non-owner analyst
    (888, "TRADER", True),    # owner trader
    (888, "ANALYST", True),   # owner analyst
])
def test_log_directory_and_native_owner_vs_non_owner(monkeypatch, uid, role, expected):
    monkeypatch.setattr(settings, "TELEGRAM_ADMIN_CHAT_ID", "888")
    menu = role_menu.menu_for_id(uid, NS(is_active=True, user_type=role))
    assert ("/log" in role_menu.directory(menu)) is expected
    assert ("log" in {c.command for c in role_menu.native_commands(menu)}) is expected
