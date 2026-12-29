"""Slice A: qualified Arabic display identity for channel/position/list cards.

A manufactured reference (row/account id dressed as a public ref) must never
reach visible text; the Arabic template is the same with or without a bound
analysis link, and transport keys (callback/deep-link ids) are unchanged.
"""
import asyncio
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from capitalguard.application.display_presentation import (
    display_ref_or_unavailable, event_label_ar, mode_label_ar,
    qualified_display_ref, source_label_ar, status_label_ar,
)
from capitalguard.domain.entities import RecommendationStatus
from capitalguard.interfaces.telegram import ui_texts as ui
from capitalguard.interfaces.telegram.keyboards import (
    build_open_recs_keyboard, public_channel_keyboard,
)

ENGLISH_LEAKS = (
    "Latest Updates", "Recommendation #", "UserTrade #", "Trader Log",
    "Tracked Signal", "Analyst Recommendation", "Source Recommendation",
    "Open Analytics", "Track Signal", "Signal Not Found", "Update Failed",
    "Prices Updated", "Time unavailable", "PnL", "N/A",
)


def _rec(**kw):
    base = dict(
        id=7, asset=NS(value="BTCUSDT"), side=NS(value="LONG"), market="Futures",
        live_price=None, entry=Decimal("100"), stop_loss=Decimal("95"),
        targets=NS(values=[{"price": "110", "close_percent": 50},
                           {"price": "120", "close_percent": 50}]),
        status=RecommendationStatus.ACTIVE, events=[], notes="",
        source_type="ANALYST_RECOMMENDATION", public_ref=None, display_ref=None,
        record_id=7, native_order_kind=None, entry_plan_terms=None,
        open_size_percent=Decimal("100"), leverage_x=None,
    )
    base.update(kw)
    return NS(**base)


@pytest.mark.parametrize("value", [
    "REC-7", "REC-000007", "TRD-7", "AN-000007", "USR-000007", "TR-7", "UT-7",
    "BATCH-7", "legacy-7", "Legacy-7", "#7", "7", 7, None, "", "  ",
    "Recommendation #7", "REC-7/R-000001", "<b>REC-7</b>",
])
def test_qualified_display_ref_rejects_manufactured(value):
    assert qualified_display_ref(value) is None
    assert display_ref_or_unavailable(value) == "المرجع غير متاح"


@pytest.mark.parametrize("value", [
    "REC-0123456789ABCDEF0123456789", "TRD-0123456789ABCDEF0123456789",
    "AN-000001/R-000013", "USR-000001/T-000004", "R-000013", "#R-000013",
    "CH-000001",
])
def test_qualified_display_ref_accepts_allocated(value):
    assert qualified_display_ref(value) == value
    assert display_ref_or_unavailable("REC-7", value) == value


def test_arabic_labels_never_echo_raw_enum_or_mode():
    assert status_label_ar("PENDING") == "بانتظار التفعيل"
    assert status_label_ar(RecommendationStatus.ACTIVE) == "توصية مفعّلة"
    assert status_label_ar("SOMETHING_NEW") == "الحالة غير متاحة"
    assert event_label_ar("ACTIVATED") == "تفعيل الدخول"
    assert event_label_ar("TP2_HIT") == "تحقّق الهدف 2"
    assert event_label_ar("FINAL_CLOSE") == "إغلاق التوصية"
    assert event_label_ar("SOMETHING_NEW") == "حدث مسجّل"
    assert mode_label_ar("AUTO") == "تلقائي"
    assert mode_label_ar("MANUAL") == "يدوي"
    # Item 18 (2026-12-29): the ordered-plan mode names itself; only a
    # genuinely unknown mode stays unnamed.
    assert mode_label_ar("NATIVE_PLAN") == "خطة منطقة مرتبة"
    assert mode_label_ar("SOME_FUTURE_MODE") is None
    assert source_label_ar("DIRECT_INPUT") == "سجل صفقاتي"
    assert source_label_ar("WHATEVER") == "توصية مسجّلة"


@pytest.mark.parametrize("source_type,badge", [
    ("DIRECT_INPUT", "سجل صفقاتي"),
    ("TRACKED_RECOMMENDATION", "توصية متابَعة"),
    ("ANALYST_RECOMMENDATION", "توصية محلل"),
])
def test_record_identity_missing_or_manufactured_ref_is_arabic_unavailable(source_type, badge):
    for display_ref, public_ref in ((None, None), ("REC-7", "TRD-7"), ("#7", None)):
        label, identity = ui._record_identity(_rec(
            source_type=source_type, display_ref=display_ref, public_ref=public_ref))
        assert badge in label
        assert "المرجع غير متاح" in identity
        assert all(leak not in label + identity for leak in ENGLISH_LEAKS)
        assert "#7" not in identity and "REC-7" not in identity


def test_record_identity_shows_qualified_refs_only():
    _, identity = ui._record_identity(_rec(
        display_ref="AN-000001/R-000013", public_ref="REC-7"))
    assert "AN-000001/R-000013" in identity and "REC-7" not in identity


def test_channel_decision_card_unlinked_is_complete_arabic():
    # Face 2k: English dictionary face, Arabic capture tag, no internal
    # reference and no manufactured number when none was assigned.
    text = ui.build_channel_decision_text(_rec(display_ref="REC-7", public_ref=None))
    assert text.startswith("🛡️ #توصية · #BTCUSDT · 📈 LONG")
    assert "⚡ Futures" in text and "🟢 Active" in text
    assert "│ 🎯 Entry:" in text and "│ 🛑 <b>SL:" in text
    assert "TP1:" in text and "TP2:" in text and "Close" in text
    assert "REC-7" not in text and "#7" not in text and "المرجع" not in text


def test_channel_decision_card_shows_qualified_identity():
    # The scoped analyst reference lives in the record/depth, never on the
    # channel face; the face identity is the per-channel display number.
    text = ui.build_channel_decision_text(_rec(display_ref="AN-000001/R-000013"),
                                          display_number=1234)
    assert text.startswith("🛡️ #توصية #1234 · #BTCUSDT")
    assert "AN-000001" not in text


def test_general_card_timeline_and_source_are_arabic():
    when = datetime(2026, 12, 21, 8, 0, tzinfo=timezone.utc)
    events = [
        NS(event_type="ACTIVATED", event_timestamp=when, event_data={"mode": "AUTO"}),
        NS(event_type="TP1_HIT", event_timestamp=when, event_data={"mode": "MANUAL"}),
        NS(event_type="FINAL_CLOSE", event_timestamp=when, event_data={"mode": "NATIVE_PLAN"}),
    ]
    text = asyncio.run(ui.build_trade_card_text(_rec(
        events=events, source_type="TRACKED_RECOMMENDATION",
        source_public_ref="REC-7", source_analyst_code=None, channel_code=None), "Bot"))
    assert "آخر التحديثات" in text
    assert "تفعيل الدخول" in text and "تحقّق الهدف 1" in text and "إغلاق التوصية" in text
    assert "تلقائي" in text and "يدوي" in text
    assert "التوصية المصدر" in text and "المرجع غير متاح" in text
    assert all(leak not in text for leak in ENGLISH_LEAKS)
    assert all(raw not in text for raw in ("ACTIVATED", "FINAL_CLOSE", "AUTO", "MANUAL", "NATIVE_PLAN", "REC-7"))


def test_public_channel_keyboard_unlinked_arabic_buttons_same_transport():
    kb = public_channel_keyboard(7, "FixtureBot")
    buttons = [b for row in kb.inline_keyboard for b in row]
    assert [b.text for b in buttons] == ["👁️ متابعة التوصية", "🛡️ سجل التوصية"]
    assert buttons[0].url.endswith("start=track_7")
    assert all(b.callback_data is None for b in buttons)  # no refresh button
    linked = public_channel_keyboard(7, "FixtureBot", scalar_delivery_id=88)
    linked_buttons = [b for row in linked.inline_keyboard for b in row]
    assert [b.text for b in linked_buttons] == ["👁️ متابعة التوصية", "🛡️ سجل التوصية"]


class _Price:
    async def get_cached_price(self, *a, **k):
        return None


@pytest.mark.asyncio
@pytest.mark.parametrize("list_type", ["activated", "history", "watchlist", "direct", "tracked"])
async def test_portfolio_list_card_missing_identity_is_arabic(list_type):
    item = NS(id=7, asset="BTCUSDT", side="LONG", entry=100, exit_price=None,
              final_pnl_percentage=None, is_user_trade=True, pnl_basis=None,
              status=NS(value="ACTIVE"), orm_status_value="ACTIVATED",
              source_type="DIRECT_INPUT", display_ref="TRD-7", public_ref=None,
              record_id=7, unified_status="ACTIVE")
    kb = await build_open_recs_keyboard([item], 1, _Price(), list_type)
    texts = " ".join(b.text for row in kb.inline_keyboard for b in row)
    # Compact card tier (whole card within 140): source icon, side,
    # entry and the unavailable-reference label stay; no raw identity.
    assert "المرجع غير متاح" in texts
    assert "📝" in texts and "LONG" in texts and "100" in texts
    assert all(leak not in texts for leak in ENGLISH_LEAKS)
    assert "TRD-7" not in texts and "ID:" not in texts
    callbacks = [b.callback_data for row in kb.inline_keyboard for b in row]
    assert any(cb and ":7:" in cb for cb in callbacks)  # transport key unchanged


def _orm_recommendation(**kw):
    from capitalguard.infrastructure.db.models import (
        ExitStrategyEnum, OrderTypeEnum, Recommendation, RecommendationStatusEnum, User,
    )
    row = Recommendation(
        id=7, analyst_id=3, asset="BTCUSDT", side="LONG", entry=100, stop_loss=95,
        targets=[{"price": "110", "close_percent": 100}],
        status=RecommendationStatusEnum.ACTIVE, market="Futures",
        order_type=OrderTypeEnum.LIMIT, exit_strategy=ExitStrategyEnum.MANUAL_CLOSE_ONLY,
        open_size_percent=Decimal("100"), is_shadow=False, notes="",
    )
    row.events = []
    row.channel_refs = []
    row.analyst = User(id=3, telegram_user_id=3003, analyst_code=None)
    row.public_ref = None
    row.analyst_sequence = None
    for key, value in kw.items():
        setattr(row, key, value)
    return row


def test_repository_recommendation_identity_origin():
    from capitalguard.infrastructure.db.models import User
    from capitalguard.infrastructure.db.repository import RecommendationRepository
    entity = RecommendationRepository._to_entity(_orm_recommendation())
    assert entity.display_ref is None and entity.scope_code is None
    entity = RecommendationRepository._to_entity(_orm_recommendation(public_ref="REC-7"))
    assert entity.display_ref is None
    entity = RecommendationRepository._to_entity(_orm_recommendation(
        analyst=User(id=3, telegram_user_id=3003, analyst_code="AN-000001"), analyst_sequence=13, public_ref="REC-7"))
    assert entity.display_ref == "AN-000001/R-000013" and entity.scope_code == "AN-000001"
    qualified = "REC-0123456789ABCDEF0123456789"
    entity = RecommendationRepository._to_entity(_orm_recommendation(public_ref=qualified))
    assert entity.display_ref == qualified


def test_repository_user_trade_identity_origin():
    from capitalguard.infrastructure.db.models import User, UserTrade, UserTradeStatusEnum
    from capitalguard.infrastructure.db.repository import RecommendationRepository

    def trade(**kw):
        row = UserTrade(
            id=9, user_id=4, asset="BTCUSDT", side="LONG", entry=100, stop_loss=95,
            targets=[{"price": "110", "close_percent": 100}],
            status=UserTradeStatusEnum.ACTIVATED, market="Futures",
            source_type="DIRECT_INPUT", pnl_percentage=None,
        )
        row.user = User(id=4, telegram_user_id=4004, user_code=None)
        row.public_ref = None
        row.trader_sequence = None
        row.source_recommendation = None
        row.watched_channel = None
        row.events = []
        row.entry_plan_terms = None
        for key, value in kw.items():
            setattr(row, key, value)
        return row

    entity = RecommendationRepository._to_entity_from_user_trade(trade())
    assert entity.display_ref is None and entity.scope_code is None
    entity = RecommendationRepository._to_entity_from_user_trade(trade(public_ref="TRD-9"))
    assert entity.display_ref is None
    entity = RecommendationRepository._to_entity_from_user_trade(trade(
        user=User(id=4, telegram_user_id=4004, user_code="USR-000001"), trader_sequence=4))
    assert entity.display_ref == "USR-000001/T-000004"


@pytest.mark.asyncio
async def test_notifier_unlinked_channel_post_and_edit_use_arabic_decision():
    from capitalguard.infrastructure.notify.telegram import TelegramNotifier
    notifier = TelegramNotifier.__new__(TelegramNotifier)
    notifier._bot_username = "FixtureBot"
    notifier.card_quote_reader = None
    notifier.native_spot_card_quote_reader = None
    notifier._send_text = AsyncMock(return_value=(-100, 18))
    notifier._edit_text = AsyncMock(return_value=True)
    rec = _rec(display_ref="REC-7")
    await notifier.post_to_channel(-100, rec, display_number=5, channel_name='Lab')
    text, kb = notifier._send_text.await_args.args[1], notifier._send_text.await_args.args[2]
    assert text.startswith("🛡️ #توصية #") and "🟢 Active" in text
    assert "REC-7" not in text and "السعر المرصود" not in text
    assert [b.text for row in kb.inline_keyboard for b in row] == ["👁️ متابعة التوصية", "🛡️ سجل التوصية"]
    assert await notifier.edit_recommendation_card_by_ids(-100, 18, rec, scalar_delivery_id=None, display_number=5, channel_name='Lab')
    text, kb = notifier._edit_text.await_args.args[2], notifier._edit_text.await_args.args[3]
    assert text.startswith("🛡️ #توصية #") and "السعر المرصود" not in text
    assert [b.text for row in kb.inline_keyboard for b in row] == ["👁️ متابعة التوصية", "🛡️ سجل التوصية"]


def test_management_list_headers_arabic_and_unknown_not_echoed():
    from capitalguard.interfaces.telegram import management_handlers as mh
    assert mh._list_header("activated") == "📋 <b>🚀 كل العناصر المفعّلة</b>"
    assert mh._list_header("direct") == "📋 <b>📝 سجل صفقاتي</b>"
    unknown = mh._list_header("<b>x</b>&<a href=\"u\">")
    assert unknown == "📋 <b>القائمة</b>"


@pytest.mark.asyncio
async def test_outbox_analyst_notice_arabic_qualified_identity(monkeypatch):
    from capitalguard.application.services import publication_outbox_service as outbox

    class _Query:
        def join(self, *a):
            return self

        def filter(self, *a):
            return self

        def first(self):
            return (555, None, "REC-7", None)

    @contextmanager
    def fake_scope():
        yield NS(query=lambda *a: _Query())

    monkeypatch.setattr(outbox, "session_scope", fake_scope)
    service = outbox.PublicationOutboxService.__new__(outbox.PublicationOutboxService)
    service.notifier = NS(send_private_text=AsyncMock())
    await service._notify_analyst_card_build_failed(7, -100123, "CREATE")
    chat_id, text = service.notifier.send_private_text.await_args.args
    assert chat_id == 555
    assert "لم يكتمل النشر" in text and "المرجع: المرجع غير متاح" in text
    assert all(raw not in text for raw in ("#7", "REC-7", "-100123", "CREATE", "FAILED"))
