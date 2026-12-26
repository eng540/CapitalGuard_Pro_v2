"""Live creation-path defects found 2026-12-26 (Aden), one batch:

1. Wizard prices step answered the generic unexpected-error text live for
   every entry type, unreproduced locally — the failure's type/location
   must be readable by the owner (/ops_status) without log access.
2. The structured editor rejected its own Arabic example: headings with
   the definite article (الأصل/الاتجاه/الدخول/الأهداف) parsed to None.
3. A pasted weighted plan stopped at «مصدر الأدلة غير متاح لهذه الخطة»
   with no approve button: the reading's entry_levels were dropped while
   entry_kind=LADDER was kept.

Prices are realistic for BTC near 49,400 at authoring time.
"""
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
from telegram.ext import ConversationHandler

from capitalguard.infrastructure.db.models import UserType
from capitalguard.infrastructure.observability import handler_failure
from capitalguard.interfaces.telegram import conversation_handlers as ch
from capitalguard.interfaces.telegram import handler_flow, text_signal_handler as tsh
from capitalguard.interfaces.telegram.parsers import editor_format_error, parse_editor_command

WEIGHTED_LEVELS = [
    {"price": Decimal("49250"), "weight_pct": Decimal("40")},
    {"price": Decimal("48950"), "weight_pct": Decimal("35")},
    {"price": Decimal("48650"), "weight_pct": Decimal("25")},
]
TARGETS = [{"price": Decimal("50400"), "close_percent": 50.0},
           {"price": Decimal("51700"), "close_percent": 50.0}]


# --- 2: the editor parses its own Arabic example ---------------------------

@pytest.mark.parametrize("text,asset,side", [
    # The two examples the bot itself shows (start_text_input_entrypoint
    # and method_chosen), verbatim.
    ("الأصل: ETHUSDT\nالاتجاه: SHORT\nالسوق: Futures\nالدخول: 3400\n"
     "وقف الخسارة: 3520\nالأهداف: 3250@50 3100@50\nملاحظات: صفقة سريعة",
     "ETHUSDT", "SHORT"),
    ("الأصل: BNBUSDT\nالاتجاه: LONG\nالدخول: 680\n"
     "وقف الخسارة: 655\nالأهداف: 710@50 740@50",
     "BNBUSDT", "LONG"),
    ("الأصل: BTCUSDT\nالاتجاه: LONG\nالدخول: 49250\n"
     "وقف الخسارة: 47750\nالأهداف: 50400@50 51700@50",
     "BTCUSDT", "LONG"),
])
def test_editor_parses_its_own_arabic_example(text, asset, side):
    parsed = parse_editor_command(text)
    assert parsed is not None
    assert parsed["asset"] == asset and parsed["side"] == side
    assert parsed["entry"] > 0 and parsed["stop_loss"] > 0
    assert len(parsed["targets"]) == 2


def test_editor_weighted_entry_with_definite_headings():
    parsed = parse_editor_command(
        "الأصل: BTCUSDT\nالاتجاه: LONG\nالدخول: 49250@40+48950@35+48650@25\n"
        "وقف الخسارة: 47750\nالأهداف: 50400@50 51700@50")
    assert parsed is not None
    assert parsed["entry_kind"] == "LADDER"
    assert [t["weight"] for t in parsed["entry_terms"]] == [
        Decimal("40"), Decimal("35"), Decimal("25")]


def test_editor_format_error_names_only_truly_missing_lines():
    detail = editor_format_error("الأصل: BTCUSDT\nالاتجاه: LONG")
    assert "المحرر ناقص عند سطر: الدخول، وقف الخسارة، الأهداف." in detail


# --- 3: pasted weighted plan keeps its levels and can be approved ----------

def _pasted_weighted_preview(**overrides):
    data = {"asset": "BTCUSDT", "side": "LONG", "entry": Decimal("49250"),
            "stop_loss": Decimal("47750"), "targets": list(TARGETS),
            "market": "Futures", "entry_kind": "LADDER",
            "entry_levels": [dict(level) for level in WEIGHTED_LEVELS]}
    data.update(overrides)
    preview = tsh.new_preview_state("نص موزون ملصوق", data, 7, None)
    preview["order_type"] = "LIMIT"
    return preview


def test_pasted_weighted_levels_become_entry_terms():
    preview = _pasted_weighted_preview()
    assert preview["entry_terms"] == [
        {"price": Decimal("49250"), "weight": Decimal("40")},
        {"price": Decimal("48950"), "weight": Decimal("35")},
        {"price": Decimal("48650"), "weight": Decimal("25")}]
    assert tsh.preview_blockers(preview) == []
    buttons = [b.text for row in tsh.preview_keyboard(preview).inline_keyboard for b in row]
    assert "✅ اعتماد واختيار القنوات" in buttons


def test_pasted_weighted_seed_draft_carries_plan_terms():
    draft = tsh.seed_draft_from_preview(_pasted_weighted_preview())
    legs = draft["entry_plan_terms"]["legs"]
    assert [(leg["price"], leg["weight"]) for leg in legs] == [
        ("49250", "40"), ("48950", "35"), ("48650", "25")]


def test_unstated_level_weight_stays_unstated_not_filled():
    levels = [dict(level) for level in WEIGHTED_LEVELS]
    levels[1]["weight_pct"] = None
    preview = _pasted_weighted_preview(entry_levels=levels)
    assert preview["entry_terms"][1]["weight"] is None
    blockers = tsh.preview_blockers(preview)
    assert any("حصة دخول غير مذكورة" in b for b in blockers)
    assert not any("مصدر الأدلة غير متاح" in b for b in blockers)


def test_malformed_level_voids_mapping_not_shortened_ladder():
    levels = [dict(level) for level in WEIGHTED_LEVELS]
    levels[1]["price"] = None
    preview = _pasted_weighted_preview(entry_levels=levels)
    assert "entry_terms" not in preview


# --- 1: wizard prices for every entry type + owner-readable failure --------

@pytest.mark.asyncio
@pytest.mark.parametrize("order_type,text", [
    ("LIMIT", "49250 47750 50400@50 51700@50"),
    ("LIMIT", "49250..48950 47750 50400@50 51700@50"),
    ("LIMIT", "49250@40+48950@35+48650@25 47750 50400@50 51700@50"),
    ("STOP_MARKET", "49800 49000 51000@50 52000@50"),
    ("MARKET", "47750 50400@50 51700@50"),
])
async def test_wizard_prices_step_opens_preview_for_every_entry_type(
        monkeypatch, order_type, text):
    actor = NS(id=101, is_bot=False)
    user = NS(id=1, is_active=True, user_type=UserType.ANALYST)
    message = NS(text=text, message_id=7, chat_id=101, chat=NS(type="private"),
                 from_user=actor, date=datetime.now(timezone.utc),
                 reply_text=AsyncMock(),
                 reply_html=AsyncMock(return_value=NS(message_id=99, chat_id=101)),
                 forward_origin=None)
    update = NS(message=message, effective_message=message, effective_user=actor,
                callback_query=None, effective_chat=message.chat)
    ctx = NS(user_data={ch.DRAFT_KEY: {"asset": "BTCUSDT", "market": "Futures",
                                       "side": "LONG", "order_type": order_type}},
             bot_data={})
    monkeypatch.setattr(ch, "handle_timeout", AsyncMock(return_value=False))
    monkeypatch.setattr(tsh, "_resolve_db_user", Mock(return_value=user))
    from capitalguard.application.services.creation_service import CreationService
    svc = CreationService.__new__(CreationService)
    monkeypatch.setattr(ch, "get_service", lambda *a, **k: svc)
    outcome = await ch.prices_handler(update, ctx)
    assert outcome == ConversationHandler.END
    preview = tsh.get_preview(ctx)
    assert preview is not None and tsh.preview_blockers(preview) == []
    message.reply_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_unexpected_failure_is_owner_readable_without_leaking_message():
    handler_failure._LAST = None
    secret = "token=SECRET-DO-NOT-LEAK"

    def boom():
        raise RuntimeError(secret)

    try:
        boom()
    except RuntimeError as exc:
        error = exc
    message = NS(reply_text=AsyncMock())
    update = NS(effective_message=message)
    context = NS(error=error)
    await handler_flow.safe_update_error_handler(update, context)
    # The user still gets exactly the fixed safe text, nothing internal.
    message.reply_text.assert_awaited_once_with(handler_flow.SAFE_FAILURE_TEXT)
    line = handler_failure.last_handler_failure_line()
    assert "RuntimeError" in line
    assert "test_creation_paths_live_defects_20261226.py" in line
    assert "boom" in line
    assert "بتوقيت عدن" in line
    assert secret not in line and "SECRET" not in line


def test_no_failure_recorded_line_is_honest():
    handler_failure._LAST = None
    assert "لا شيء مسجل" in handler_failure.last_handler_failure_line()
