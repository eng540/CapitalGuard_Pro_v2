"""Outputs E Telegram regressions: list-card budget and /log role contract.

The whole list card is one button within the 140-character budget:
full labels when they fit, then compact, then terse, instead of
raising the budget to 200, stacking buttons, or cutting a field.  An unnamed channel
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


def _card(kb):
    """The single card button, whole within the 140 budget."""
    buttons = [b for row in kb.inline_keyboard for b in row
               if b.callback_data and b.callback_data.startswith("pos:")]
    assert len(buttons) == 1
    assert len(buttons[0].text) <= 140
    return buttons[0].text


@pytest.mark.asyncio
@pytest.mark.parametrize("list_type", ["activated", "watchlist", "history"])
async def test_unnamed_channel_label_status_stop_next_and_pnl_inside_card(list_type):
    item = _item(channel_title=None, channel_name="   ",
                 unified_status="CLOSED" if list_type == "history" else "ACTIVE")
    card = _card(await build_open_recs_keyboard([item], 1, _Prices(), list_type))
    assert "قناة غير مسماة" in card
    assert "CH-000123" not in card and "-1001234567890" not in card
    assert "46500" in card and "47800" in card and "CG-1" in card
    if list_type == "activated":
        assert "مفعّلة" in card
        assert "العائد: +1.49%" in card and "47000" in card
    elif list_type == "history":
        assert "مغلقة" in card and "العائد: +1.70%" in card
        assert "47000" in card and "47800" in card
    else:
        assert "47700" in card and "47000" in card


@pytest.mark.asyncio
async def test_long_named_channel_shortened_not_financial_fields():
    long_title = "قناة التداول اليومي للعملات الرقمية والتحليل الفني " * 6
    kb = await build_open_recs_keyboard(
        [_item(channel_title=long_title)], 1, _Prices(), "activated")
    card = _card(kb)  # asserts the whole card is within 140
    assert "القناة: قناة التداول" in card and "…" in card
    assert "CH-000123" not in card
    # The fields the old ordering pushed past the 140 cut all survive
    # whole inside the single card button.
    assert "47800" in card and "مفعّلة" in card and "46500" in card
    assert "العائد: +1.49%" in card and "47000" in card
    assert "المرجع: CG-1" in card


@pytest.mark.asyncio
@pytest.mark.parametrize("list_type", ["activated", "watchlist", "history"])
async def test_realistic_worst_case_fields_whole_within_140_card(list_type):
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
    card = _card(kb)  # asserts the whole card is within 140
    assert "📡" in card and "1000000MOGUSDT" in card and "SHORT" in card
    assert "0.00001234" in card and "تالٍ 0.00000987" in card
    assert "0.00001111" in card and "AN-000001/R-000013" in card
    assert "قناة" in card and "…" in card
    assert "CH-000123" not in card and "-1001234567890" not in card
    if list_type == "history":
        # Tightest tier: status text and the legacy-last-exit basis
        # both survive (basis wording compressed), exit whole.
        assert "مغلقة" in card and "آخر خروج -12.34%" in card
        assert "دخول 0.00001111" in card and "خروج 0.00000999" in card
        assert "0.00000999" in card
    elif list_type == "activated":
        assert "مفعّلة" in card and "العائد: +9.99%" in card
    else:
        assert "سعر 0.00001" in card


@pytest.mark.asyncio
async def test_mog_history_unnamed_channel_status_and_labels_within_140():
    item = _item(
        asset="1000000MOGUSDT", side="SHORT",
        source_type="TRACKED_RECOMMENDATION",
        entry="0.00001111", exit_price="0.00000999",
        final_pnl_percentage=-12.34, pnl_basis="LEGACY_LAST_EXIT",
        stop_loss="0.00001234", unified_status="CLOSED",
        channel_title="   ", channel_name=None,
        display_ref="AN-000001/R-000013", public_ref=None,
        targets=[{"price": "0.00000987", "close_percent": "50"}],
    )
    card = _card(await build_open_recs_keyboard([item], 1, _Prices(), "history"))
    assert "مغلقة" in card and "قناة غير مسماة" in card
    assert "آخر خروج -12.34%" in card
    assert "دخول 0.00001111" in card and "خروج 0.00000999" in card
    assert "0.00001234" in card and "0.00000987" in card
    assert "AN-000001/R-000013" in card
    assert "CH-000123" not in card and "-1001234567890" not in card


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
    # The reviewer's short-BTC case: 157 chars pushed the reference
    # past 140; in compact labels the short channel keeps its full
    # label with no ellipsis and the reference stays on the card.
    card = _card(await build_open_recs_keyboard([_item()], 1, _Prices(), "activated"))
    assert "القناة: قناتي · المرجع: CG-1" in card
    assert "…" not in card
    # History too: a tighter label tier keeps the short channel whole
    # instead of stubbing it to fit fuller labels.
    hist = _card(await build_open_recs_keyboard(
        [_item(unified_status="CLOSED")], 1, _Prices(), "history"))
    assert "قناتي" in hist and "…" not in hist
    assert "مغلقة" in hist and "العائد: +1.70%" in hist and "CG-1" in hist


@pytest.mark.asyncio
async def test_history_pnl_basis_and_channel_stay_on_card():
    item = _item(pnl_basis="EXITS_INCOMPLETE", unified_status="CLOSED")
    card = _card(await build_open_recs_keyboard([item], 1, _Prices(), "history"))
    assert "العائد (بيانات جزئية): +1.70%" in card
    assert "قناتي" in card
    assert "مغلقة" in card and "47800" in card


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
