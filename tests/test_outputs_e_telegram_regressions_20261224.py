"""Outputs E Telegram regressions: list-card budget and /log role contract.

Every list-card button is within the 140-character budget: full
labels when they fit, then compact, then terse, and a card whose
widest supported values cannot fit one button continues whole and
labelled on following buttons with the same callback -- never by
raising the budget, dropping or shortening a field, gluing fields
together, or cutting the channel title.  An unnamed channel keeps
its Arabic label without leaking an internal code, a
whitespace-only channel_title never blocks a real channel_name,
PnL stays on the card, and /log is advertised to a trader or the
owner only.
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
    """The card buttons, each whole within the 140 budget.

    Ordinary cards are one button; a card whose widest supported
    values cannot honestly fit continues whole on following
    buttons with the same callback, so the joined text is the card.
    """
    buttons = [b for row in kb.inline_keyboard for b in row
               if b.callback_data and b.callback_data.startswith("pos:")]
    assert buttons
    assert all(len(b.text) <= 140 for b in buttons)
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
async def test_long_named_channel_whole_not_financial_fields():
    long_title = "قناة التداول اليومي للعملات الرقمية والتحليل الفني " * 6
    kb = await build_open_recs_keyboard(
        [_item(channel_title=long_title)], 1, _Prices(), "activated")
    card = _card(kb)  # asserts every card button is within 140
    # The whole title survives word for word (six repetitions), with
    # no ellipsis stub, and the financial fields stay labelled.
    assert "القناة: قناة التداول" in card and "…" not in card
    assert card.count("التحليل الفني") == 6
    assert "CH-000123" not in card
    assert "SL:46500" in card and "TP:47800" in card
    assert "مفعّلة" in card and "عائد:+1.49%" in card
    assert "دخول:47000" in card and "المرجع: CG-1" in card


@pytest.mark.asyncio
@pytest.mark.parametrize("list_type", ["activated", "watchlist", "history"])
async def test_realistic_worst_case_fields_whole_within_140_card(list_type):
    # Realistic worst lengths together: the longest source label, a
    # 14-character symbol, 8-decimal prices, the LEGACY_LAST_EXIT PnL
    # basis label, a long channel title and a scoped reference.  No
    # field, number, or channel title word is cut.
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
    assert "1000000MOGUSDT" in card and "SHORT" in card
    assert "SL:0.00001234" in card and "TP:0.00000987" in card
    assert "دخول:0.00001111" in card and "AN-000001/R-000013" in card
    assert card.count("التحليل الفني") == 6 and "…" not in card
    assert "CH-000123" not in card and "-1001234567890" not in card
    if list_type == "history":
        # Closed status text, entry/exit named in words, legacy
        # basis tagged, every number whole.
        assert "🏁" in card and "مغلقة" in card
        assert "خروج:0.00000999" in card and "قديم:-12.34%" in card
    elif list_type == "activated":
        assert "مفعّلة" in card and "عائد:+9.99%" in card
    else:
        assert "سعر:0.00001" in card


@pytest.mark.asyncio
@pytest.mark.parametrize("channel_title,channel_expected", [
    ("قناتي", "قناتي"),                            # short: whole
    ("قناة التداول اليومي للعملات الرقمية والتحليل الفني " * 6,
     "قناة التداول اليومي للعملات الرقمية والتحليل الفني"),  # long: whole
    ("   ", "قناة غير مسماة"),                     # unnamed: Arabic label
])
async def test_mog_history_channel_variants_status_labels_within_140(
        channel_title, channel_expected):
    # The 148-character unnamed MOG row and its short/long siblings:
    # every button within 140, closed status visible, entry/exit
    # named, numbers, channel title and reference whole, no leak.
    item = _item(
        asset="1000000MOGUSDT", side="SHORT",
        source_type="TRACKED_RECOMMENDATION",
        entry="0.00001111", exit_price="0.00000999",
        final_pnl_percentage=-12.34, pnl_basis="LEGACY_LAST_EXIT",
        stop_loss="0.00001234", unified_status="CLOSED",
        channel_title=channel_title, channel_name=None,
        display_ref="AN-000001/R-000013", public_ref=None,
        targets=[{"price": "0.00000987", "close_percent": "50"}],
    )
    card = _card(await build_open_recs_keyboard([item], 1, _Prices(), "history"))
    assert "🏁" in card and "مغلقة" in card and channel_expected in card
    assert "…" not in card
    assert ("وقف:0.00001234" in card or "SL:0.00001234" in card)
    assert ("تالٍ:0.00000987" in card or "TP:0.00000987" in card)
    assert "دخول:0.00001111" in card and "خروج:0.00000999" in card
    assert "قديم:-12.34%" in card and "AN-000001/R-000013" in card
    assert "CH-000123" not in card and "-1001234567890" not in card


@pytest.mark.asyncio
async def test_mog_history_pre_entry_cancel_icon_in_tightest_tier():
    # Pre-entry termination in the tightest tier keeps its 🚫 icon
    # (never 🏁), with the closed status text and named entry/exit.
    from types import SimpleNamespace as _NS
    item = _item(
        asset="1000000MOGUSDT", side="SHORT",
        source_type="TRACKED_RECOMMENDATION",
        entry="0.00001111", exit_price=None,
        final_pnl_percentage=None, pnl_basis=None,
        stop_loss="0.00001234", unified_status="CLOSED",
        status=_NS(value="CLOSED"),
        events=[_NS(event_type="INVALIDATED")],
        channel_title="قناة التداول اليومي للعملات الرقمية والتحليل الفني " * 6,
        channel_name=None,
        display_ref="AN-000001/R-000013", public_ref=None,
        targets=[{"price": "0.00000987", "close_percent": "50"}],
    )
    card = _card(await build_open_recs_keyboard([item], 1, _Prices(), "history"))
    assert "🚫" in card and "🏁" not in card
    assert "مغلقة" in card
    assert "دخول:0.00001111" in card and "خروج:غير متاح" in card
    assert "SL:0.00001234" in card and "TP:0.00000987" in card
    assert card.count("التحليل الفني") == 6 and "…" not in card
    assert "AN-000001/R-000013" in card


@pytest.mark.asyncio
async def test_history_card_numbers_whole_not_rounded_to_six_figures():
    item = _item(
        entry="67156.9617", exit_price="68123.4567",
        stop_loss="66111.2222", unified_status="CLOSED",
        targets=[{"price": "69123.4567", "close_percent": "50"}],
    )
    card = _card(await build_open_recs_keyboard([item], 1, _Prices(), "history"))
    assert "مغلقة" in card
    for whole in ("67156.9617", "68123.4567", "66111.2222", "69123.4567"):
        assert whole in card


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


def _btc_boundary_item(**over):
    # Six-digit BTC with eight decimals on stop/next/entry/exit:
    # the unnamed history card was 141 and the named one overflowed
    # before channel shortening.  No field may be cut to fit.
    base = dict(
        entry="123456.12345678", exit_price="124456.12345678",
        final_pnl_percentage=-12.34, pnl_basis="LEGACY_LAST_EXIT",
        stop_loss="122456.12345678", unified_status="CLOSED",
        source_type="TRACKED_RECOMMENDATION",
        display_ref="AN-000001/R-000013", public_ref=None,
        targets=[{"price": "125456.12345678", "close_percent": "50"}],
    )
    base.update(over)
    return _item(**base)


@pytest.mark.asyncio
@pytest.mark.parametrize("channel_title,channel_expected", [
    ("قناة التداول اليومي للعملات الرقمية والتحليل الفني " * 6,
     "قناة التداول اليومي للعملات الرقمية والتحليل الفني"),  # long: whole
    ("قناتي", "قناتي"),  # named short: whole
    ("   ", "غير مسماة"),  # unnamed: the 141 boundary case
])
async def test_btc_six_digit_eight_decimal_history_within_140_no_field_lost(
        channel_title, channel_expected):
    card = _card(await build_open_recs_keyboard(
        [_btc_boundary_item(channel_title=channel_title)],
        1, _Prices(), "history"))
    assert "🏁" in card and "BTCUSDT" in card and "LONG" in card
    assert "مغلقة" in card and channel_expected in card
    for whole in ("122456.12345678", "125456.12345678",
                  "123456.12345678", "124456.12345678", "-12.34%",
                  "AN-000001/R-000013"):
        assert whole in card
    assert "دخول" in card and "خروج" in card and "قديم" in card
    assert "CH-000123" not in card and "-1001234567890" not in card


@pytest.mark.asyncio
@pytest.mark.parametrize("channel_title", [
    "قناة التداول اليومي للعملات الرقمية والتحليل الفني " * 6, "   ",
])
async def test_btc_boundary_worst_lengths_within_140_no_field_lost(channel_title):
    # SHORT + scoped USR reference + three-digit PnL on top of the
    # six-digit/eight-decimal prices, named and unnamed.
    item = _btc_boundary_item(
        channel_title=channel_title, side="SHORT",
        final_pnl_percentage=-123.45,
        display_ref="USR-000001/T-000004", public_ref=None)
    card = _card(await build_open_recs_keyboard([item], 1, _Prices(), "history"))
    assert "مغلقة" in card and "SHORT" in card
    for whole in ("122456.12345678", "125456.12345678",
                  "123456.12345678", "124456.12345678", "-123.45%",
                  "USR-000001/T-000004"):
        assert whole in card
    assert "دخول" in card and "خروج" in card and "قديم" in card
    if channel_title.strip():
        assert card.count("التحليل الفني") == 6 and "…" not in card
    else:
        assert "غير مسماة" in card


@pytest.mark.asyncio
@pytest.mark.parametrize("channel_title", [
    "قناة التداول اليومي للعملات الرقمية والتحليل الفني " * 6, "   ",
])
async def test_btc_boundary_pre_entry_cancellation_tightest_tier(channel_title):
    # Actual pre-entry cancellation at the boundary lengths: 🚫 (never
    # 🏁), closed status text, entry whole, exit/PnL declared
    # unavailable, reference whole -- named and unnamed within 140.
    item = _btc_boundary_item(
        channel_title=channel_title, exit_price=None,
        final_pnl_percentage=None, pnl_basis=None,
        status=NS(value="CLOSED"), events=[NS(event_type="INVALIDATED")],
        display_ref="AN-000001/R-000013", public_ref=None)
    card = _card(await build_open_recs_keyboard([item], 1, _Prices(), "history"))
    assert "🚫" in card and "🏁" not in card and "مغلقة" in card
    assert "122456.12345678" in card and "125456.12345678" in card
    assert "دخول" in card and "123456.12345678" in card
    assert "خروج" in card and "غير متاح" in card
    assert "AN-000001/R-000013" in card
    if not channel_title.strip():
        assert "غير مسماة" in card


@pytest.mark.asyncio
@pytest.mark.parametrize("channel_title,marker", [
    (None, "غير"), ("قناة الإشارات الذهبية اليومية", "قناة"),
])
async def test_extreme_precision_history_card_within_140(channel_title, marker):
    item = _item(
        entry="123456789012.12345678", exit_price="123456789111.12345678",
        stop_loss="123456789000.12345678", unified_status="CLOSED",
        final_pnl_percentage=-12.34, pnl_basis="LEGACY_LAST_EXIT",
        channel_title=channel_title, channel_name=None,
        display_ref="AN-000001/R-000013", public_ref=None,
        targets=[{"price": "123456789222.12345678", "close_percent": "50"}],
    )
    card = _card(await build_open_recs_keyboard([item], 1, _Prices(), "history"))
    assert "مغلقة" in card and marker in card
    assert "123456789012.12345678" in card
    assert "123456789111.12345678" in card
    assert "AN-000001/R-000013" in card and "-12.34%" in card
def test_card_budget_absolute_beyond_realistic_overflow():
    from capitalguard.interfaces.telegram.keyboards import (
        _CHANNEL_SLOT, _card_within_budget)
    tiers = [[
        "🏁 BTCUSDT LONG مغلقة",
        "وقف 0.00000999 تالٍ 0.00001234",
        "العائد (سجل قديم بآخر خروج): -12.34% دخول 0.00001000 خروج 0.00000999",
        f"القناة: {_CHANNEL_SLOT} · المرجع: CG-123456789",
    ]]
    # No all-field tier fits and no blind truncation runs: the
    # builder continues the card on further buttons instead.
    assert _card_within_budget(tiers, "قناة" * 80) is None


@pytest.mark.asyncio
async def test_btc_six_digit_unnamed_history_card_whole_within_140():
    # Reviewer boundary case: BTCUSDT history, unnamed channel,
    # six-integer-digit prices with eight decimals.  The previous
    # tightest tier returned 141 characters unchecked; the
    # labelled continuation keeps every field whole, buttons <=140.
    item = _item(
        entry="101234.12345678", exit_price="102345.12345678",
        stop_loss="100123.12345678", unified_status="CLOSED",
        channel_title=None, channel_name=None,
        display_ref="AN-000001/R-000013", public_ref=None,
        final_pnl_percentage=-12.34, pnl_basis="LEGACY_LAST_EXIT",
        targets=[{"price": "103456.12345678", "close_percent": "50"}],
    )
    card = _card(await build_open_recs_keyboard([item], 1, _Prices(), "history"))
    assert "🏁" in card and "مغلقة" in card
    assert "SL:100123.12345678" in card and "TP:103456.12345678" in card
    assert "دخول:101234.12345678" in card and "خروج:102345.12345678" in card
    assert "قديم:-12.34%" in card
    assert "غير مسماة" in card and "AN-000001/R-000013" in card
    assert "CH-000123" not in card


@pytest.mark.asyncio
@pytest.mark.parametrize("channel_title", [None, "قناة التداول اليومي للعملات الرقمية والتحليل الفني " * 6])
async def test_max_supported_precision_history_card_within_140(channel_title):
    # Widest supported precision (Numeric(20,8): twelve integer
    # digits, eight decimals) on the named and unnamed end paths:
    # stop and target stay separate and labelled, entry/exit stay
    # named in words, asset/reference/channel whole, the unnamed
    # marker readable -- no cryptic initials or glued fields.
    item = _item(
        entry="101234567890.12345678", exit_price="102345678901.12345678",
        stop_loss="100123456789.12345678", unified_status="CLOSED",
        channel_title=channel_title, channel_name=None,
        display_ref="AN-000001/R-000013", public_ref=None,
        final_pnl_percentage=-12.34, pnl_basis="LEGACY_LAST_EXIT",
        targets=[{"price": "103456789012.12345678", "close_percent": "50"}],
    )
    card = _card(await build_open_recs_keyboard([item], 1, _Prices(), "history"))
    assert "🏁" in card and "مغلقة" in card and "BTCUSDT" in card
    assert "SL:100123456789.12345678" in card
    assert "TP:103456789012.12345678" in card
    assert "دخول:101234567890.12345678" in card
    assert "خروج:102345678901.12345678" in card
    assert "قديم:-12.34%" in card and "AN-000001/R-000013" in card
    assert "CH-000123" not in card and "…" not in card
    if channel_title is None:
        assert "قناة غير مسماة" in card
    else:
        assert card.count("التحليل الفني") == 6


@pytest.mark.asyncio
@pytest.mark.parametrize("list_type,status", [
    ("activated", "ACTIVE"), ("watchlist", "WATCHLIST")])
async def test_max_supported_precision_open_card_within_140(list_type, status):
    item = _item(
        entry="101234567890.12345678", stop_loss="100123456789.12345678",
        unified_status=status, channel_title=None, channel_name=None,
        display_ref="AN-000001/R-000013", public_ref=None,
        targets=[{"price": "103456789012.12345678", "close_percent": "50"}],
    )
    card = _card(await build_open_recs_keyboard([item], 1, _Prices(), list_type))
    assert "101234567890.12345678" in card
    assert "غير مسماة" in card and "AN-000001/R-000013" in card
    assert ("مفعّلة" in card) if list_type == "activated" else ("بانتظار الدخول" in card)


@pytest.mark.asyncio
async def test_pre_entry_cancel_widest_bounds_within_140():
    # A pre-entry cancellation at the widest bounds (24-character
    # symbol, 40-character reference, widest prices): 🚫 never 🏁,
    # status/entry/exit words, unnamed label and whole reference
    # all survive, every button within 140.
    from types import SimpleNamespace as _NS
    ref = "REC-" + "a" * 36
    item = _item(
        asset="ABCDEFGHIJKLMNOPQRSTUVWX",
        entry="101234567890.12345678", exit_price=None,
        final_pnl_percentage=None, pnl_basis=None,
        stop_loss="100123456789.12345678", unified_status="CLOSED",
        status=_NS(value="CLOSED"),
        events=[_NS(event_type="INVALIDATED")],
        channel_title=None, channel_name=None,
        display_ref=None, public_ref=ref,
        targets=[{"price": "103456789012.12345678", "close_percent": "50"}],
    )
    card = _card(await build_open_recs_keyboard([item], 1, _Prices(), "history"))
    assert "🚫" in card and "🏁" not in card and "مغلقة" in card
    assert "دخول:101234567890.12345678" in card
    assert "خروج:غير متاح" in card and "عائد:غير متاح" in card
    assert "غير مسماة" in card and ref in card
    # Nothing is dropped at the widest bounds: asset, labelled
    # stop/target, status and the whole reference all survive.
    assert "ABCDEFGHIJKLMNOPQRSTUVWX" in card
    assert "SL:100123456789.12345678" in card
    assert "TP:103456789012.12345678" in card


@pytest.mark.asyncio
@pytest.mark.parametrize("channel_title", [None, "قناة التداول اليومي للعملات الرقمية والتحليل الفني " * 6])
async def test_long_symbol_max_precision_card_within_140(channel_title):
    # 14-character symbol at Numeric(20,8) precision, named and
    # unnamed: labelled SL/TP and entry/exit, whole asset,
    # reference and channel title, readable unnamed marker.
    item = _item(
        asset="1000000MOGUSDT", side="SHORT",
        entry="123456789012.12345678", exit_price="123456789111.12345678",
        stop_loss="123456789000.12345678", unified_status="CLOSED",
        channel_title=channel_title, channel_name=None,
        display_ref="AN-000001/R-000013", public_ref=None,
        final_pnl_percentage=-12.34, pnl_basis="LEGACY_LAST_EXIT",
        targets=[{"price": "123456789222.12345678", "close_percent": "50"}],
    )
    card = _card(await build_open_recs_keyboard([item], 1, _Prices(), "history"))
    assert "🏁" in card and "مغلقة" in card and "1000000MOGUSDT" in card
    assert "SL:123456789000.12345678" in card
    assert "TP:123456789222.12345678" in card
    assert "دخول:123456789012.12345678" in card
    assert "خروج:123456789111.12345678" in card
    assert "قديم:-12.34%" in card and "AN-000001/R-000013" in card
    assert "…" not in card
    if channel_title is None:
        assert "قناة غير مسماة" in card
    else:
        assert card.count("التحليل الفني") == 6


@pytest.mark.asyncio
@pytest.mark.parametrize("tail", ["", " للمتابعة اليومية الشاملة المستمرة"])
async def test_similar_prefix_channels_stay_distinguishable(tail):
    # Channels sharing a long prefix and differing only in a suffix
    # -- or only in the middle, with a common tail -- must not
    # render byte-identical cards: the whole title is on the card.
    prefix = "قناة التداول اليومي للعملات الرقمية والتحليل الفني المتقدم "
    cards = []
    for token in ("BTC", "ETH"):
        item = _btc_boundary_item(channel_title=prefix + token + tail)
        cards.append(_card(await build_open_recs_keyboard(
            [item], 1, _Prices(), "history")))
    assert cards[0] != cards[1]
    assert prefix.strip() in cards[0] and prefix.strip() in cards[1]
    assert "BTC" in cards[0] and "ETH" in cards[1]
    assert "…" not in cards[0] and "…" not in cards[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("channel_title", [
    None, "قناة التداول اليومي للعملات الرقمية والتحليل الفني " * 6])
async def test_widest_bounds_no_field_dropped(channel_title):
    # Reviewer matrix at the schema bounds together: 24-char asset,
    # SHORT with the longest PnL, Numeric(20,8) stop/target/entry/
    # exit, a 40-character reference, named and unnamed channel.
    # Every required field survives whole, each button <=140.
    ref = "REC-" + "a" * 36
    item = _item(
        asset="ABCDEFGHIJKLMNOPQRSTUVWX", side="SHORT",
        entry="101234567890.12345678", exit_price="102345678901.12345678",
        stop_loss="100123456789.12345678", unified_status="CLOSED",
        channel_title=channel_title, channel_name=None,
        display_ref=None, public_ref=ref,
        final_pnl_percentage=-123.45, pnl_basis="LEGACY_LAST_EXIT",
        targets=[{"price": "103456789012.12345678", "close_percent": "50"}],
    )
    card = _card(await build_open_recs_keyboard([item], 1, _Prices(), "history"))
    assert "🏁" in card and "مغلقة" in card and "SHORT" in card
    assert "ABCDEFGHIJKLMNOPQRSTUVWX" in card
    for whole in ("100123456789.12345678", "103456789012.12345678",
                  "101234567890.12345678", "102345678901.12345678",
                  "-123.45%", ref):
        assert whole in card
    assert "SL:100123456789.12345678" in card
    assert "TP:103456789012.12345678" in card
    assert "دخول:101234567890.12345678" in card
    assert "خروج:102345678901.12345678" in card
    assert "قديم:-123.45%" in card and "…" not in card
    if channel_title is None:
        assert "قناة غير مسماة" in card
    else:
        assert card.count("التحليل الفني") == 6


@pytest.mark.asyncio
async def test_widest_pre_entry_cancellation_fields_preserved():
    ref = "REC-" + "b" * 36
    item = _item(
        asset="ABCDEFGHIJKLMNOPQRSTUVWX", side="SHORT",
        entry="101234567890.12345678", exit_price=None,
        stop_loss="100123456789.12345678", unified_status="CLOSED",
        status=NS(value="CLOSED"), events=[NS(event_type="INVALIDATED")],
        channel_title=None, channel_name=None,
        display_ref=None, public_ref=ref,
        final_pnl_percentage=None, pnl_basis=None,
        targets=[{"price": "103456789012.12345678", "close_percent": "50"}],
    )
    card = _card(await build_open_recs_keyboard([item], 1, _Prices(), "history"))
    assert "🚫" in card and "🏁" not in card and "مغلقة" in card
    assert "ABCDEFGHIJKLMNOPQRSTUVWX" in card and ref in card
    assert "SL:100123456789.12345678" in card
    assert "TP:103456789012.12345678" in card
    assert "دخول:101234567890.12345678" in card
    assert "خروج:غير متاح" in card and "قناة غير مسماة" in card


@pytest.mark.asyncio
@pytest.mark.parametrize("word", ["A" * 160, "ق" * 160])
async def test_overlong_word_continuation_distinct_from_word_break(word):
    # Reviewer reproduction: one 160-char word vs the same first
    # 140 chars, a space, then the rest.  The rendered cards must
    # differ, and «القناة:» must never be a standalone button.
    whole = await build_open_recs_keyboard(
        [_item(channel_title=word)], 1, _Prices(), "activated")
    broken = await build_open_recs_keyboard(
        [_item(channel_title=word[:140] + " " + word[140:])],
        1, _Prices(), "activated")
    whole_texts = [b.text for row in whole.inline_keyboard for b in row
                   if b.callback_data and b.callback_data.startswith("pos:")]
    broken_texts = [b.text for row in broken.inline_keyboard for b in row
                    if b.callback_data and b.callback_data.startswith("pos:")]
    assert whole_texts != broken_texts
    assert all(len(t) <= 140 for t in whole_texts + broken_texts)
    assert "القناة:" not in whole_texts + broken_texts
    assert any("…" in t for t in whole_texts)


@pytest.mark.asyncio
async def test_real_portfolio_path_carries_title_and_whole_decimal(db_session):
    """Management list path: ORM -> TradeService -> keyboard.

    Analyst and personal rows, named and unnamed channels, exact
    Numeric(20,8) entry/exit: the authorized title and every digit
    survive conversion; no injected title or string price.
    """
    from decimal import Decimal

    from capitalguard.application.services.trade_service import TradeService
    from capitalguard.domain.entities import (
        RecommendationStatus, UserTradeStatus, UserType)
    from capitalguard.infrastructure.db.models import (
        Channel, Recommendation, User, UserTrade, WatchedChannel)
    from capitalguard.infrastructure.db.models.channel_catalog import ChannelCatalog
    from capitalguard.infrastructure.db.repository import RecommendationRepository

    analyst = User(telegram_user_id=910001, user_type=UserType.ANALYST,
                   is_active=True)
    trader = User(telegram_user_id=910002, user_type=UserType.TRADER,
                  is_active=True)
    db_session.add_all([analyst, trader]); db_session.flush()
    catalog = ChannelCatalog(telegram_channel_id=-100910001,
                             title="قناة المحلل الحقيقية")
    db_session.add(catalog); db_session.flush()
    channel = Channel(analyst_id=analyst.id, telegram_channel_id=-100910001,
                      title="قناة المحلل الحقيقية",
                      channel_catalog_id=catalog.id)
    watched = WatchedChannel(user_id=trader.id,
                             telegram_channel_id=-100910002,
                             channel_title="قناة المتداول الحقيقية")
    unnamed = WatchedChannel(user_id=trader.id,
                             telegram_channel_id=-100910003,
                             channel_title=None)
    db_session.add_all([channel, watched, unnamed]); db_session.flush()
    entry = Decimal("123456789012.12345678")
    exit_price = Decimal("123456789111.12345678")
    rec = Recommendation(
        analyst_id=analyst.id, channel_id=channel.id, asset="BTCUSDT",
        side="LONG", entry=entry, stop_loss=Decimal("123456789000.12345678"),
        targets=[{"price": "123456789222.12345678", "close_percent": "50"}],
        status=RecommendationStatus.CLOSED, exit_price=exit_price)
    trades = [
        UserTrade(user_id=trader.id, watched_channel_id=watched.id,
                  asset="ETHUSDT", side="LONG", entry=entry,
                  stop_loss=Decimal("123456789000.12345678"),
                  targets=[{"price": "123456789222.12345678",
                            "close_percent": "50"}],
                  status=UserTradeStatus.CLOSED, close_price=exit_price,
                  pnl_percentage=Decimal("1.7000"), pnl_basis="WEIGHTED_EXITS"),
        UserTrade(user_id=trader.id, watched_channel_id=unnamed.id,
                  asset="SOLUSDT", side="LONG", entry=entry,
                  stop_loss=Decimal("123456789000.12345678"),
                  targets=[{"price": "123456789222.12345678",
                            "close_percent": "50"}],
                  status=UserTradeStatus.CLOSED, close_price=exit_price,
                  pnl_percentage=Decimal("1.7000"), pnl_basis="WEIGHTED_EXITS"),
    ]
    db_session.add_all([rec, *trades]); db_session.flush()
    service = TradeService(repo=RecommendationRepository(),
                           notifier=None, market_data_service=None,
                           price_service=None, creation_service=None,
                           lifecycle_service=None)
    analyst_items = service.get_analyst_history_for_user(
        db_session, str(analyst.telegram_user_id))
    trader_items = service.get_history_for_user(
        db_session, str(trader.telegram_user_id))
    assert [i.channel_title for i in analyst_items] == ["قناة المحلل الحقيقية"]
    assert {i.channel_title for i in trader_items} == {
        "قناة المتداول الحقيقية", None}
    for item in analyst_items + trader_items:
        assert item.exit_price == exit_price
        card = _card(await build_open_recs_keyboard(
            [item], 1, _Prices(), "history"))
        assert "123456789012.12345678" in card
        assert "123456789111.12345678" in card
        assert "دخول:غير متاح" not in card and "خروج:غير متاح" not in card
    analyst_card = _card(await build_open_recs_keyboard(
        analyst_items, 1, _Prices(), "history"))
    assert "قناة المحلل الحقيقية" in analyst_card
    trader_cards = [_card(await build_open_recs_keyboard(
        [i], 1, _Prices(), "history")) for i in trader_items]
    assert any("قناة المتداول الحقيقية" in c for c in trader_cards)
    assert any("قناة غير مسماة" in c for c in trader_cards)


@pytest.mark.asyncio
@pytest.mark.parametrize("word", ["A" * 160, "ق" * 160])
async def test_literal_ellipsis_title_distinct_from_continuation(word):
    # A literal «… …» after char 131 is title data, not the
    # inserted continuation marker: exact button boundaries, and
    # the title reconstructs whole from the buttons alone.
    literal_title = word[:131] + "… …" + word[131:]
    joiner_title = word[:131] + "\u2060" + word[131:]
    head = "🟢 BTCUSDT LONG مفعّلة\nSL:46500 TP:47800\nعائد:+1.49% دخول:47000"
    expected = {
        word: [head, f"القناة: {word[:131]}…",
               f"…{word[131:]}\nالمرجع: CG-1"],
        literal_title: [head, f"القناة: {word[:131]}…",
                        f"……\u2060 …\u2060{word[131:]}\nالمرجع: CG-1"],
        joiner_title: [head, f"القناة: {word[:131]}…",
                       f"…\u2060\u2060{word[131:]}\nالمرجع: CG-1"],
    }
    def texts(kb):
        return [b.text for row in kb.inline_keyboard for b in row
                if b.callback_data and b.callback_data.startswith("pos:")]
    def reconstruct(buttons):
        first = buttons[1].removeprefix("القناة: ")
        second = buttons[2].split("\n")[0]
        assert first.endswith("…") and second.startswith("…")
        joined = first[:-1] + second[1:]
        return joined.replace("…\u2060", "…").replace(
            "\u2060\u2060", "\u2060")
    rendered = {}
    for title, want in expected.items():
        kb = await build_open_recs_keyboard(
            [_item(channel_title=title)], 1, _Prices(), "activated")
        rendered[title] = texts(kb)
        assert rendered[title] == want
        assert [len(t) for t in rendered[title]] == [62, 140, len(want[2])]
        assert reconstruct(rendered[title]) == title
    assert len({tuple(v) for v in rendered.values()}) == 3


@pytest.mark.asyncio
async def test_tracked_trade_unnamed_watched_channel_never_borrows_source_title(db_session):
    """Watched B unnamed + source primary A named + another ref.

    Reloaded ORM rows through TradeService: the personal card
    keeps B's unnamed marker, never A's or the other ref's title.
    """
    from decimal import Decimal

    from capitalguard.application.services.trade_service import TradeService
    from capitalguard.domain.entities import (
        RecommendationStatus, UserTradeStatus, UserType)
    from capitalguard.infrastructure.db.models import (
        Channel, Recommendation, User, UserTrade, WatchedChannel)
    from capitalguard.infrastructure.db.models.channel_catalog import ChannelCatalog
    from capitalguard.infrastructure.db.models.recommendation_channel_ref import (
        RecommendationChannelRef)
    from capitalguard.infrastructure.db.repository import RecommendationRepository

    analyst = User(telegram_user_id=920001, user_type=UserType.ANALYST,
                   is_active=True)
    trader = User(telegram_user_id=920002, user_type=UserType.TRADER,
                  is_active=True)
    db_session.add_all([analyst, trader]); db_session.flush()
    cat_a = ChannelCatalog(telegram_channel_id=-100920001, title="قناة أ")
    cat_c = ChannelCatalog(telegram_channel_id=-100920003, title="قناة ج")
    db_session.add_all([cat_a, cat_c]); db_session.flush()
    channel_a = Channel(analyst_id=analyst.id,
                        telegram_channel_id=-100920001, title="قناة أ",
                        channel_catalog_id=cat_a.id)
    watched_b = WatchedChannel(user_id=trader.id,
                               telegram_channel_id=-100920002,
                               channel_title=None)
    db_session.add_all([channel_a, watched_b]); db_session.flush()
    rec = Recommendation(
        analyst_id=analyst.id, channel_id=channel_a.id, asset="BTCUSDT",
        side="LONG", entry=Decimal("47000"),
        stop_loss=Decimal("46500"),
        targets=[{"price": "47800", "close_percent": "50"}],
        status=RecommendationStatus.CLOSED,
        exit_price=Decimal("47800"))
    db_session.add(rec); db_session.flush()
    db_session.add_all([
        RecommendationChannelRef(recommendation_id=rec.id,
                                 channel_catalog_id=cat_a.id,
                                 channel_sequence=1),
        RecommendationChannelRef(recommendation_id=rec.id,
                                 channel_catalog_id=cat_c.id,
                                 channel_sequence=1),
    ])
    trade = UserTrade(
        user_id=trader.id, source_recommendation_id=rec.id,
        watched_channel_id=watched_b.id, asset="BTCUSDT", side="LONG",
        entry=Decimal("47000"), stop_loss=Decimal("46500"),
        targets=[{"price": "47800", "close_percent": "50"}],
        status=UserTradeStatus.CLOSED, close_price=Decimal("47800"),
        pnl_percentage=Decimal("1.7000"), pnl_basis="WEIGHTED_EXITS",
        source_type="TRACKED_RECOMMENDATION")
    db_session.add(trade); db_session.flush()
    db_session.expire_all()
    service = TradeService(repo=RecommendationRepository(), notifier=None,
                           market_data_service=None, price_service=None,
                           creation_service=None, lifecycle_service=None)
    items = service.get_history_for_user(
        db_session, str(trader.telegram_user_id))
    assert len(items) == 1 and items[0].channel_title is None
    card = _card(await build_open_recs_keyboard(
        items, 1, _Prices(), "history"))
    assert "قناة غير مسماة" in card
    assert "قناة أ" not in card and "قناة ج" not in card


@pytest.mark.asyncio
async def test_same_identity_publication_ref_title_fallback(db_session):
    """Same-channel fallback only, on reloaded ORM rows.

    Analyst primary A is unnamed/unlinked but its own publication
    ref is titled (another ref is not borrowed); tracked watched
    B is unnamed/unlinked among A/B/C publications and resolves
    B's own ref title, never A's or C's.
    """
    from decimal import Decimal

    from capitalguard.application.services.trade_service import TradeService
    from capitalguard.domain.entities import (
        RecommendationStatus, UserTradeStatus, UserType)
    from capitalguard.infrastructure.db.models import (
        Channel, Recommendation, User, UserTrade, WatchedChannel)
    from capitalguard.infrastructure.db.models.channel_catalog import ChannelCatalog
    from capitalguard.infrastructure.db.models.recommendation_channel_ref import (
        RecommendationChannelRef)
    from capitalguard.infrastructure.db.repository import RecommendationRepository

    analyst = User(telegram_user_id=930001, user_type=UserType.ANALYST,
                   is_active=True)
    trader = User(telegram_user_id=930002, user_type=UserType.TRADER,
                  is_active=True)
    db_session.add_all([analyst, trader]); db_session.flush()
    cats = {}
    for key, tg, title in (("a", -100930001, "قناة أ نفسها"),
                           ("b", -100930002, "قناة ب نفسها"),
                           ("c", -100930003, "قناة ج أخرى")):
        cats[key] = ChannelCatalog(telegram_channel_id=tg, title=title)
    db_session.add_all(cats.values()); db_session.flush()
    channel_a = Channel(analyst_id=analyst.id,
                        telegram_channel_id=-100930001, title=None,
                        channel_catalog_id=None)
    watched_b = WatchedChannel(user_id=trader.id,
                               telegram_channel_id=-100930002,
                               channel_title=None)
    db_session.add_all([channel_a, watched_b]); db_session.flush()
    common = dict(asset="BTCUSDT", side="LONG", entry=Decimal("47000"),
                  stop_loss=Decimal("46500"),
                  targets=[{"price": "47800", "close_percent": "50"}],
                  status=RecommendationStatus.CLOSED,
                  exit_price=Decimal("47800"))
    analyst_rec = Recommendation(analyst_id=analyst.id,
                                 channel_id=channel_a.id, **common)
    source_rec = Recommendation(analyst_id=analyst.id,
                                channel_id=channel_a.id, **common)
    db_session.add_all([analyst_rec, source_rec]); db_session.flush()
    db_session.add_all([
        RecommendationChannelRef(recommendation_id=analyst_rec.id,
                                 channel_catalog_id=cats["a"].id,
                                 channel_sequence=1),
        RecommendationChannelRef(recommendation_id=analyst_rec.id,
                                 channel_catalog_id=cats["c"].id,
                                 channel_sequence=1),
        RecommendationChannelRef(recommendation_id=source_rec.id,
                                 channel_catalog_id=cats["a"].id,
                                 channel_sequence=2),
        RecommendationChannelRef(recommendation_id=source_rec.id,
                                 channel_catalog_id=cats["b"].id,
                                 channel_sequence=1),
        RecommendationChannelRef(recommendation_id=source_rec.id,
                                 channel_catalog_id=cats["c"].id,
                                 channel_sequence=2),
    ])
    trade = UserTrade(
        user_id=trader.id, source_recommendation_id=source_rec.id,
        watched_channel_id=watched_b.id, asset="BTCUSDT", side="LONG",
        entry=Decimal("47000"), stop_loss=Decimal("46500"),
        targets=[{"price": "47800", "close_percent": "50"}],
        status=UserTradeStatus.CLOSED, close_price=Decimal("47800"),
        pnl_percentage=Decimal("1.7000"), pnl_basis="WEIGHTED_EXITS",
        source_type="TRACKED_RECOMMENDATION")
    db_session.add(trade); db_session.flush()
    analyst_tg, trader_tg = "930001", "930002"
    db_session.expunge_all()  # force a real ORM reload from the DB
    service = TradeService(repo=RecommendationRepository(), notifier=None,
                           market_data_service=None, price_service=None,
                           creation_service=None, lifecycle_service=None)
    analyst_items = service.get_analyst_history_for_user(
        db_session, analyst_tg)
    assert {i.channel_title for i in analyst_items} == {"قناة أ نفسها"}
    trader_items = service.get_history_for_user(db_session, trader_tg)
    assert len(trader_items) == 1
    assert trader_items[0].channel_title == "قناة ب نفسها"
    card = _card(await build_open_recs_keyboard(
        trader_items, 1, _Prices(), "history"))
    assert "قناة ب نفسها" in card
    assert "قناة أ نفسها" not in card and "قناة ج أخرى" not in card


def _pg_matrix_url(url):
    """Parsed CG_TEST_PG_URL iff it cannot point anywhere else.

    Loopback/socket host and a cg_test* database, judged on the
    effective connection target: libpq query parameters override
    the URL host/database (``?host=``/``?dbname=``/``?hostaddr=``/
    ``?service=``), so only a local ``host`` override and a few
    non-redirecting parameters are allowed at all.
    """
    from sqlalchemy.engine import make_url

    if not url or not url.startswith("postgresql"):
        return None
    try:
        parsed = make_url(url)
    except Exception:
        return None
    if set(parsed.query) - {"host", "sslmode", "connect_timeout",
                             "application_name"}:
        return None
    hosts = {str(h) for h in (parsed.host,
                              parsed.query.get("host")) if h}
    local = all(h.startswith("/") or h in ("127.0.0.1", "localhost",
                                            "::1") for h in hosts)
    if not local or not (parsed.database or "").startswith("cg_test"):
        return None
    return parsed


@pytest.mark.parametrize("url,ok", [
    ("postgresql+psycopg2://postgres@127.0.0.1:5432/cg_test_ci", True),
    ("postgresql+psycopg2://postgres@/cg_test_ci?host=/tmp/sock", True),
    ("postgresql+psycopg2://postgres@[::1]/cg_test_ci", True),
    ("postgresql+psycopg2://postgres@evil.example/cg_test_ci", False),
    ("postgresql+psycopg2://postgres@127.0.0.1/prod", False),
    # Query parameters override the URL target in libpq: a local
    # URL host/database must never launder a remote override.
    ("postgresql+psycopg2://postgres@127.0.0.1/cg_test_ci"
     "?host=evil.example", False),
    ("postgresql+psycopg2://postgres@127.0.0.1/cg_test_ci"
     "?dbname=prod", False),
    ("postgresql+psycopg2://postgres@127.0.0.1/cg_test_ci"
     "?hostaddr=203.0.113.9", False),
    ("postgresql+psycopg2://postgres@127.0.0.1/cg_test_ci"
     "?service=prod", False),
    ("not-a-url", False),
    ("", False),
])
def test_pg_matrix_url_guard(url, ok):
    assert (_pg_matrix_url(url) is not None) is ok


@pytest.mark.asyncio
async def test_pg_reloaded_channel_title_matrix():
    """Real PostgreSQL reload matrix (CI postgres-integration job).

    Guards first (loopback/socket host, cg_test* database, exact
    disposable cluster id); only then a dedicated cg_test*
    database is created, built by Alembic head (never create_all,
    never TRUNCATE on a shared database), seeded, committed and
    disposed, and read back through a brand new engine/session:
    B named by bound catalog and by unbound ref, B unnamed with
    an actual B ref bound and unbound, same-identity fallback,
    conflicting Telegram/catalog identifiers rejected for the
    analyst and the tracked trade, active and history, exact
    titles/codes, exact continuation reconstruction and no
    leaked title/code/identifier on any card.
    """
    import os
    from decimal import Decimal
    from pathlib import Path

    url = os.environ.get("CG_TEST_PG_URL", "")
    parsed = _pg_matrix_url(url)
    if parsed is None:
        pytest.skip("CG_TEST_PG_URL must be loopback/socket cg_test*")
    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import sessionmaker

    from capitalguard.application.services.trade_service import TradeService
    from capitalguard.domain.entities import (
        RecommendationStatus, UserTradeStatus, UserType)
    from capitalguard.infrastructure.db.models import (
        Channel, Recommendation, User, UserTrade, WatchedChannel)
    from capitalguard.infrastructure.db.models.channel_catalog import ChannelCatalog
    from capitalguard.infrastructure.db.models.recommendation_channel_ref import (
        RecommendationChannelRef)
    from capitalguard.infrastructure.db.repository import RecommendationRepository

    probe = create_engine(url)
    try:
        with probe.connect() as conn:
            cluster = str(conn.execute(text(
                "select system_identifier from pg_control_system()"
            )).scalar())
    finally:
        probe.dispose()
    if cluster != os.environ.get("CG_TEST_PG_CLUSTER_ID", ""):
        pytest.skip("CG_TEST_PG_CLUSTER_ID does not match disposable cluster")

    # Dedicated disposable database on the guarded cluster.
    db_name = "cg_test_e_title_" + os.urandom(6).hex()
    admin = create_engine(url, isolation_level="AUTOCOMMIT")
    dedicated_url = parsed.set(database=db_name).render_as_string(
        hide_password=False)
    engine = None
    try:
        with admin.connect() as conn:
            conn.exec_driver_sql(f'CREATE DATABASE "{db_name}"')
        # Migrated schema: Alembic head, asserted at head.
        from alembic import command as alembic_command
        from alembic.config import Config as AlembicConfig
        from alembic.script import ScriptDirectory
        root = Path(__file__).resolve().parents[1]
        cfg = AlembicConfig(str(root / "alembic.ini"))
        cfg.set_main_option("script_location", str(root / "alembic"))
        head = ScriptDirectory.from_config(cfg).get_current_head()
        prev_db_url = os.environ.get("DATABASE_URL")
        os.environ["DATABASE_URL"] = dedicated_url.replace(
            "postgresql+psycopg2://", "postgresql+psycopg://", 1)
        try:
            alembic_command.upgrade(cfg, "head")
        finally:
            if prev_db_url is None:
                os.environ.pop("DATABASE_URL", None)
            else:
                os.environ["DATABASE_URL"] = prev_db_url
        engine = create_engine(dedicated_url)
        with engine.connect() as conn:
            version = conn.execute(text(
                "select version_num from alembic_version")).scalar()
        assert version == head

        long_title = "قناةب" * 32  # one 160-char word: continuation
        session = sessionmaker(bind=engine, expire_on_commit=False)()
        analyst = User(telegram_user_id=940001,
                       user_type=UserType.ANALYST, is_active=True)
        trader = User(telegram_user_id=940002,
                      user_type=UserType.TRADER, is_active=True)
        trader2 = User(telegram_user_id=940003,
                       user_type=UserType.TRADER, is_active=True)
        session.add_all([analyst, trader, trader2]); session.flush()
        cat = {}
        for key, tg, title, code in (
                ("a", -100940001, "قناة أ", "CH-A940"),
                ("c", -100940003, "قناة ج", "CH-C940"),
                ("bb", -100940010, long_title, "CH-BB940"),
                ("br", -100940011, "قناة ب المرجع", "CH-BR940"),
                ("bu", -100940012, None, "CH-BU940"),
                ("d", -100940004, None, "CH-D940"),
                ("f", -100940006, "قناة و نفسها", "CH-F940"),
                ("x", -100940020, "قناة س المرجع", "CH-X940"),
                ("y", -100940021, None, "CH-Y940"),
                ("z", -100940022, "قناة ز المرجع", "CH-Z940"),
                ("w", -100940023, "قناة و الخاصة فهرس", "CH-W940"),
                ("g", -100940024, "قناة غ الفهرس", "CH-G940"),
                ("h", -100940025, None, "CH-H940"),
                # Stored title equal to the Telegram id itself, in
                # the catalog, the channel and the watched row.
                ("i", -1009610001, "-1009610001", "CH-I961"),
                # Id-sample titles in front of a legitimate
                # same-identity catalog title, which must win.
                ("j", -1009610002, "قناة شرعية خلف المعرف",
                 "CH-J961"),
                # Id-shaped title DIFFERENT from this channel's own
                # Telegram id (-100940027): legitimate, preserved.
                ("k", -100940027, "-100990027", "CH-K940"),
                # Unrelated publication ref whose Telegram id
                # equals K's legitimate title: must not suppress it.
                ("u", -100990027, "قناة غير متعلقة", "CH-U990")):
            cat[key] = ChannelCatalog(telegram_channel_id=tg,
                                      title=title, channel_code=code)
        session.add_all(cat.values()); session.flush()

        def channel(tg, title, cat_key):
            row = Channel(
                analyst_id=analyst.id, telegram_channel_id=tg,
                title=title,
                channel_catalog_id=cat[cat_key].id if cat_key else None)
            session.add(row); session.flush()
            return row

        ch = {
            "a": channel(-100940001, "قناة أ", "a"),
            "d": channel(-100940004, "قناة د الحقيقية", "d"),
            "f": channel(-100940006, None, None),
            "x": channel(-100940020, "قناة س المصدر", "x"),
            # Source bound to A's catalog though its Telegram id is Y.
            "y": channel(-100940021, "قناة ص المصدر", "a"),
            # Analyst identity conflict: Telegram Z, catalog link A.
            "z": channel(-100940022, None, "a"),
            # Own title survives a conflicting catalog link; the
            # linked catalog's title/code never lend.
            "w": channel(-100940023, "قناة و الخاصة", "a"),
            # Analyst bound path: channel unnamed, its bound
            # catalog alone carries the title/code.
            "g": channel(-100940024, None, "g"),
            # Unbound source with a title, same Telegram id as a
            # bound watched row: Telegram alone must not lend it.
            "h": channel(-100940025, "قناة ح المصدر", None),
            "i": channel(-1009610001, "-1009610001", "i"),
            "j": channel(-1009610002, "-1009610002", "j"),
            "k": channel(-100940027, "-100990027", "k"),
        }

        def watched(user, tg, cat_key, title=None):
            row = WatchedChannel(
                user_id=user.id, telegram_channel_id=tg,
                channel_catalog_id=cat[cat_key].id if cat_key else None,
                channel_title=title)
            session.add(row); session.flush()
            return row

        watch = {
            # B named by its bound catalog (long title), refs A/B/C.
            "bb": watched(trader, -100940010, "bb"),
            # B named by unbound ref only, refs A/B/C.
            "br": watched(trader, -100940011, None),
            # B unnamed with an actual B ref, bound and unbound.
            "bu": watched(trader, -100940012, "bu"),
            "b2": watched(trader2, -100940012, None),
            # Same identity as source D: watched/catalog titles
            # NULL, the primary Channel row carries the title.
            "d": watched(trader, -100940004, "d"),
            # Conflict: Telegram X, catalog link A; ref/source X.
            "x": watched(trader, -100940020, "a"),
            # Watched Y bound to Y; source Y bound to A.
            "y": watched(trader, -100940021, "y"),
            # Own watched title, conflicting catalog link A.
            "w": watched(trader, -100940023, "a", "قناة مشاهدة خاصة"),
            # Bound to unnamed H; unbound titled source H and no
            # H ref: title stays unknown, bound code is its own.
            "h": watched(trader, -100940025, "h"),
            "i": watched(trader, -1009610001, "i", "-1009610001"),
            "j": watched(trader, -1009610002, "j", "-1009610002"),
            "k": watched(trader, -100940027, "k", "-100990027"),
        }

        seq = 0

        def rec(channel_row, status, asset, ref_keys):
            nonlocal seq
            seq += 1
            row = Recommendation(
                analyst_id=analyst.id, channel_id=channel_row.id,
                asset=asset, side="LONG", entry=Decimal("47000"),
                stop_loss=Decimal("46500"),
                targets=[{"price": "47800", "close_percent": "50"}],
                status=status,
                exit_price=Decimal("47800")
                if status == RecommendationStatus.CLOSED else None)
            session.add(row); session.flush()
            session.add_all([
                RecommendationChannelRef(
                    recommendation_id=row.id,
                    channel_catalog_id=cat[k].id, channel_sequence=seq)
                for k in ref_keys])
            session.flush()
            return row

        # (prefix, watch, source, refs, title, code, owner tg)
        tracked = (
            ("BB", "bb", "a", ("a", "bb", "c"), long_title,
             "CH-BB940", "940002"),
            ("BR", "br", "a", ("a", "br", "c"), "قناة ب المرجع",
             "CH-BR940", "940002"),
            ("BU", "bu", "a", ("a", "bu", "c"), None,
             "CH-BU940", "940002"),
            ("B2", "b2", "a", ("a", "bu", "c"), None,
             "CH-BU940", "940003"),
            ("DD", "d", "d", ("d", "a"), "قناة د الحقيقية",
             "CH-D940", "940002"),
            ("XX", "x", "x", ("x", "a", "c"), None, None, "940002"),
            ("YY", "y", "y", ("y", "a", "c"), None,
             "CH-Y940", "940002"),
            ("WW", "w", "w", ("w", "a"), "قناة مشاهدة خاصة",
             None, "940002"),
            ("HH", "h", "h", ("a", "c"), None,
             "CH-H940", "940002"),
            # Title = Telegram id everywhere: unnamed, no id printed.
            ("II", "i", "i", ("i",), None, "CH-I961", "940002"),
            # Legitimate catalog title behind id-sample titles wins.
            ("JJ", "j", "j", ("j",), "قناة شرعية خلف المعرف",
             "CH-J961", "940002"),
            # Different-shape title preserved on PG reload.
            ("KK", "k", "k", ("k", "a", "c", "u"), "-100990027",
             "CH-K940", "940002"),
        )
        # (prefix, channel, refs, title, code)
        analyst_cases = (
            ("AA", "a", ("a", "c"), "قناة أ", "CH-A940"),
            ("FF", "f", ("f", "c"), "قناة و نفسها", None),
            ("ZZ", "z", ("z", "a", "c"), None, None),
            ("WA", "w", ("w", "a"), "قناة و الخاصة", None),
            ("GG", "g", ("g", "c"), "قناة غ الفهرس", "CH-G940"),
            ("IA", "i", ("i",), None, "CH-I961"),
            ("JA", "j", ("j",), "قناة شرعية خلف المعرف", "CH-J961"),
            ("KA", "k", ("k", "a", "c", "u"), "-100990027", "CH-K940"),
        )
        expected = {}  # asset -> (title, code, list_type, owner)
        for prefix, wkey, skey, ref_keys, title, code, owner in tracked:
            for suffix, rstatus, tstatus, list_type in (
                    ("A", RecommendationStatus.ACTIVE,
                     UserTradeStatus.ACTIVATED, "activated"),
                    ("H", RecommendationStatus.CLOSED,
                     UserTradeStatus.CLOSED, "history")):
                asset = f"{prefix}{suffix}USDT"
                source = rec(ch[skey], rstatus, asset, ref_keys)
                session.add(UserTrade(
                    user_id=watch[wkey].user_id,
                    source_recommendation_id=source.id,
                    watched_channel_id=watch[wkey].id, asset=asset,
                    side="LONG", entry=Decimal("47000"),
                    stop_loss=Decimal("46500"),
                    targets=[{"price": "47800", "close_percent": "50"}],
                    status=tstatus,
                    close_price=Decimal("47800")
                    if tstatus == UserTradeStatus.CLOSED else None,
                    pnl_percentage=Decimal("1.7000")
                    if tstatus == UserTradeStatus.CLOSED else None,
                    pnl_basis="WEIGHTED_EXITS",
                    source_type="TRACKED_RECOMMENDATION"))
                expected[asset] = (title, code, list_type, owner)
        analyst_expected = {}
        for prefix, ckey, ref_keys, title, code in analyst_cases:
            for suffix, status, list_type in (
                    ("A", RecommendationStatus.ACTIVE, "activated"),
                    ("H", RecommendationStatus.CLOSED, "history")):
                asset = f"{prefix}{suffix}USDT"
                rec(ch[ckey], status, asset, ref_keys)
                analyst_expected[asset] = (title, code, list_type)
        session.commit(); session.close(); engine.dispose()

        # Reload: new engine and session, nothing carried in memory.
        engine = create_engine(dedicated_url)
        session = sessionmaker(bind=engine, expire_on_commit=False)()
        service = TradeService(
            repo=RecommendationRepository(), notifier=None,
            market_data_service=None, price_service=None,
            creation_service=None, lifecycle_service=None)
        all_titles = {t for t in (
            "قناة أ", "قناة ج", "قناة ب المرجع", "قناة د الحقيقية",
            "قناة و نفسها", "قناة س المرجع", "قناة س المصدر",
            "قناة ص المصدر", "قناة ز المرجع", "قناة و الخاصة",
            "قناة و الخاصة فهرس", "قناة مشاهدة خاصة",
            "قناة غ الفهرس", "قناة ح المصدر",
            "قناة شرعية خلف المعرف", "-100990027")}
        all_codes = {c.channel_code for c in cat.values()}

        async def check(item, title, code, list_type):
            assert item.channel_title == title, item.asset
            assert item.channel_code == code, item.asset
            kb = await build_open_recs_keyboard(
                [item], 1, _Prices(), list_type)
            card = _card(kb)  # <=140 each, one callback
            for leaked in all_titles - {title}:
                assert leaked not in card, (item.asset, leaked)
            for leaked_code in all_codes:
                assert leaked_code not in card, item.asset
            assert "-100940" not in card, item.asset
            assert "-1009610001" not in card, item.asset
            assert "-1009610002" not in card, item.asset
            if title is None:
                assert "قناة غير مسماة" in card, item.asset
            elif title == long_title:
                buttons = [b.text for row in kb.inline_keyboard
                           for b in row if b.callback_data
                           and b.callback_data.startswith("pos:")]
                start = next(i for i, t in enumerate(buttons)
                             if "القناة: " in t)
                first = buttons[start].split("القناة: ", 1)[1]
                second = buttons[start + 1].split("\n")[0]
                assert first.endswith("…") and second.startswith("…")
                # Exact reconstruction from the buttons alone.
                assert first[:-1] + second[1:] == long_title
            else:
                assert title in card, item.asset

        for owner in ("940002", "940003"):
            items = (service.get_open_positions_for_user(session, owner)
                     + service.get_history_for_user(session, owner))
            by_asset = {i.asset.value: i for i in items}
            for asset, (title, code, list_type, want_owner) \
                    in expected.items():
                if want_owner == owner:
                    await check(by_asset[asset], title, code, list_type)
        analyst_items = (
            service.get_open_positions_for_user(session, "940001")
            + service.get_analyst_history_for_user(session, "940001"))
        analyst_by_asset = {i.asset.value: i for i in analyst_items}
        for asset, (title, code, list_type) in analyst_expected.items():
            await check(analyst_by_asset[asset], title, code, list_type)
        session.close()
    finally:
        if engine is not None:
            engine.dispose()
        with admin.connect() as conn:
            conn.exec_driver_sql(
                f'DROP DATABASE IF EXISTS "{db_name}" WITH (FORCE)')
        admin.dispose()


@pytest.mark.asyncio
async def test_tracked_trade_same_channel_identity_title_fallback(db_session):
    """Watched/catalog titles NULL, same Telegram+catalog identity
    as the source primary channel: its real title is shown."""
    from decimal import Decimal

    from capitalguard.application.services.trade_service import TradeService
    from capitalguard.domain.entities import (
        RecommendationStatus, UserTradeStatus, UserType)
    from capitalguard.infrastructure.db.models import (
        Channel, Recommendation, User, UserTrade, WatchedChannel)
    from capitalguard.infrastructure.db.models.channel_catalog import ChannelCatalog
    from capitalguard.infrastructure.db.repository import RecommendationRepository

    analyst = User(telegram_user_id=930001, user_type=UserType.ANALYST,
                   is_active=True)
    trader = User(telegram_user_id=930002, user_type=UserType.TRADER,
                  is_active=True)
    db_session.add_all([analyst, trader]); db_session.flush()
    catalog = ChannelCatalog(telegram_channel_id=-100930001, title=None)
    db_session.add(catalog); db_session.flush()
    channel = Channel(analyst_id=analyst.id,
                      telegram_channel_id=-100930001,
                      title="قناة الهوية نفسها",
                      channel_catalog_id=catalog.id)
    watched = WatchedChannel(user_id=trader.id,
                             telegram_channel_id=-100930001,
                             channel_catalog_id=catalog.id,
                             channel_title=None)
    db_session.add_all([channel, watched]); db_session.flush()
    rec = Recommendation(
        analyst_id=analyst.id, channel_id=channel.id, asset="BTCUSDT",
        side="LONG", entry=Decimal("47000"), stop_loss=Decimal("46500"),
        targets=[{"price": "47800", "close_percent": "50"}],
        status=RecommendationStatus.CLOSED, exit_price=Decimal("47800"))
    db_session.add(rec); db_session.flush()
    trade = UserTrade(
        user_id=trader.id, source_recommendation_id=rec.id,
        watched_channel_id=watched.id, asset="BTCUSDT", side="LONG",
        entry=Decimal("47000"), stop_loss=Decimal("46500"),
        targets=[{"price": "47800", "close_percent": "50"}],
        status=UserTradeStatus.CLOSED, close_price=Decimal("47800"),
        pnl_percentage=Decimal("1.7000"), pnl_basis="WEIGHTED_EXITS",
        source_type="TRACKED_RECOMMENDATION")
    db_session.add(trade); db_session.flush(); db_session.expire_all()
    service = TradeService(repo=RecommendationRepository(), notifier=None,
                           market_data_service=None, price_service=None,
                           creation_service=None, lifecycle_service=None)
    items = service.get_history_for_user(
        db_session, str(trader.telegram_user_id))
    assert [i.channel_title for i in items] == ["قناة الهوية نفسها"]
    card = _card(await build_open_recs_keyboard(
        items, 1, _Prices(), "history"))
    assert "قناة الهوية نفسها" in card
    assert "قناة غير مسماة" not in card


@pytest.mark.asyncio
@pytest.mark.parametrize("list_type", ["activated", "history"])
async def test_title_equal_to_telegram_id_never_printed(list_type):
    item = _item(channel_title="-1009610001")
    item.channel_id = -1009610001
    card = _card(await build_open_recs_keyboard(
        [item], 1, _Prices(), list_type))
    assert "-1009610001" not in card
    assert "غير مسماة" in card
    # Id-shaped but different from the trusted id: legitimate.
    other = _item(channel_title="-100990027")
    other.channel_id = -100940027
    other.channel_telegram_id = -100940027
    card = _card(await build_open_recs_keyboard(
        [other], 1, _Prices(), list_type))
    assert "-100990027" in card
    # Exact match against the carried trusted id is suppressed
    # even with no channel_id on the item.
    exact = _item(channel_title="-100940027")
    exact.channel_id = None
    exact.channel_telegram_id = -100940027
    card = _card(await build_open_recs_keyboard(
        [exact], 1, _Prices(), list_type))
    assert "-100940027" not in card
    assert "غير مسماة" in card


def test_title_equal_to_other_ref_id_not_suppressed():
    """Only the concerned identity's id suppresses its title."""
    from types import SimpleNamespace as NS2

    from capitalguard.infrastructure.db.repository import (
        RecommendationRepository)
    primary = NS2(title="-100990027", telegram_channel_id=-100940027,
                  channel_catalog_id=7,
                  catalog=NS2(id=7, telegram_channel_id=-100940027,
                              title="-100990027"))
    other_ref = NS2(channel_catalog=NS2(
        id=9, telegram_channel_id=-100990027, title="قناة أخرى"))
    assert RecommendationRepository._authorized_channel_title(
        primary, [other_ref]) == "-100990027"
    exact = NS2(title="-100940027", telegram_channel_id=-100940027,
                channel_catalog_id=7,
                catalog=NS2(id=7, telegram_channel_id=-100940027,
                            title="قناة شرعية خلف المعرف"))
    assert RecommendationRepository._authorized_channel_title(
        exact, [other_ref]) == "قناة شرعية خلف المعرف"


@pytest.mark.asyncio
@pytest.mark.parametrize("title", ["-100123", "1009610001",
                                   "قناة 1009610001"])
async def test_legitimate_numeric_title_preserved(title):
    card = _card(await build_open_recs_keyboard(
        [_item(channel_title=title)], 1, _Prices(), "activated"))
    assert title in card
