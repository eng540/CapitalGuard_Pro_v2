"""Outputs E Telegram regressions: list-card budget and /log role contract.

Every list-card button stays within the 140-character budget: the card
is packed whole across stacked buttons with the same callback instead
of raising the budget to 200 or cutting a field.  An unnamed channel
keeps its Arabic label without leaking an internal code, a
whitespace-only channel_title never blocks a real channel_name, a long
named channel is shortened instead of the financial fields or the
reference, PnL stays on the card, and /log is advertised to a trader
or the owner only.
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


def _card_buttons(kb):
    """The stacked card buttons (same callback), excluding chrome."""
    return [b for row in kb.inline_keyboard for b in row
            if b.callback_data and b.callback_data.startswith("pos:")]


def _card(kb):
    buttons = _card_buttons(kb)
    assert buttons and all(len(b.text) <= 140 for b in buttons)
    assert len({b.callback_data for b in buttons}) == 1
    return "\n".join(b.text for b in buttons)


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
    kb = await build_open_recs_keyboard(
        [_item(channel_title=long_title)], 1, _Prices(), "activated")
    card = _card(kb)  # asserts every card button is within 140
    assert "القناة: قناة التداول اليومي" in card and "…" in card
    assert "CH-000123" not in card
    # The fields the old ordering pushed past the 140 cut all survive
    # whole, packed across the stacked card buttons.
    assert "الهدف التالي: 47800" in card
    assert "الحالة: مفعّلة" in card and "وقف الخسارة: 46500" in card
    assert "العائد: +1.49%" in card and "الدخول: 47000" in card
    assert "المرجع: CG-1" in card


@pytest.mark.asyncio
@pytest.mark.parametrize("list_type", ["activated", "watchlist", "history"])
async def test_realistic_worst_case_fields_whole_within_140_per_button(list_type):
    # Realistic worst lengths together: the longest source label, a
    # 14-character symbol, 8-decimal prices, the LEGACY_LAST_EXIT PnL
    # basis label, a long channel title and a scoped reference.  No
    # field or number is cut; only the channel label is shortened.
    item = _item(
        asset="1000000MOGUSDT", side="SHORT",
        source_type="TRACKED_RECOMMENDATION",
        entry="0.00001111", exit_price="0.00000999",
        final_pnl_percentage=-12.34, pnl_basis="LEGACY_LAST_EXIT",
        stop_loss="0.00001234", unified_status="CLOSED" if list_type == "history" else "ACTIVE",
        channel_title="قناة التداول اليومي للعملات الرقمية والتحليل الفني " * 6,
        display_ref="AN-000001/R-000013", public_ref=None,
        targets=[{"price": "0.00000987", "close_percent": "50"}],
    )

    class Prices:
        async def get_cached_price(self, asset, market):
            return 0.00001000

    kb = await build_open_recs_keyboard([item], 1, Prices(), list_type)
    card = _card(kb)  # asserts every card button is within 140
    assert "توصية متابَعة" in card and "1000000MOGUSDT" in card
    assert "بيع SHORT" in card
    assert "وقف الخسارة: 0.00001234" in card
    assert "الهدف التالي: 0.00000987" in card
    assert "الدخول: 0.00001111" in card
    assert "المرجع: AN-000001/R-000013" in card
    assert "القناة: قناة التداول اليومي" in card and "…" in card
    assert "CH-000123" not in card and "-1001234567890" not in card
    if list_type == "history":
        assert "الحالة: مغلقة" in card
        assert "العائد (سجل قديم بآخر خروج): -12.34%" in card
        assert "الخروج: 0.00000999" in card
    elif list_type == "activated":
        assert "الحالة: مفعّلة" in card and "العائد: +9.99%" in card
    else:
        assert "السعر الحالي: 0.00001" in card


@pytest.mark.asyncio
@pytest.mark.parametrize("title,name,expected", [
    ("   ", "قناة حقيقية", "القناة: قناة حقيقية"),
    (" \t\n ", "  قناة   حقيقية  ", "القناة: قناة حقيقية"),
    ("قناة العنوان", "قناة الاسم", "القناة: قناة العنوان"),
    ("   ", "   ", "قناة غير مسماة"),
    (None, "CH-000123", "قناة غير مسماة"),
    ("   ", "-1001234567890", "قناة غير مسماة"),
])
async def test_first_non_blank_channel_name_wins_without_code_leak(title, name, expected):
    card = _card(await build_open_recs_keyboard(
        [_item(channel_title=title, channel_name=name)], 1, _Prices(), "activated"))
    assert expected in card
    assert "CH-000123" not in card and "-1001234567890" not in card
    assert "المرجع: CG-1" in card


@pytest.mark.asyncio
async def test_short_channel_and_reference_whole_without_ellipsis():
    # The reviewer's short-BTC case: 157 chars in one button pushed the
    # reference past 140; packed whole, the short channel keeps its
    # full label with no ellipsis and the reference stays on the card.
    card = _card(await build_open_recs_keyboard([_item()], 1, _Prices(), "activated"))
    assert "القناة: قناتي · المرجع: CG-1" in card
    assert "…" not in card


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
