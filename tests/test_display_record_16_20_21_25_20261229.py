"""Items 16+20+21+25 (2026-12-29): display/record batch regressions.

16: activation basis named honestly (written entry for LIMIT/MARKET,
    never «غير مخزن» as if lost); observed-price absence names its cause
    and the refresh press fetches the existing timed venue quote.
20: every writer event type has an Arabic label; only unknown future
    types stay generic.
21: automatic final-target close after a partial (PARTIAL_FINAL) is
    Take Profit with trophy when every target hit is recorded, never
    Manual; without hit proof it stays undeclared, never Manual.
25: short named notes on the channel face; long notes off the face and
    full in the record read.
"""
import asyncio
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace as NS

from capitalguard.application.display_presentation import event_label_ar
from capitalguard.application.services.audit_service import AuditService
from capitalguard.application.services.recommendation_record import _notes
from capitalguard.interfaces.telegram.commands import _basis_flags_line
from capitalguard.interfaces.telegram.ui_texts import (
    _build_status_dashboard, build_channel_face_text,
)


def ev(kind, data=None):
    return NS(event_type=kind, event_data=data or {}, event_timestamp=None, id=0)


def rec(**over):
    base = dict(
        asset="BTCUSDT", side="LONG", status="ACTIVE", order_type="LIMIT",
        market="Futures", leverage_x=20, entry=Decimal(100000),
        stop_loss=Decimal(95000),
        targets=NS(values=[NS(price=Decimal(110000), close_percent=50),
                           NS(price=Decimal(120000), close_percent=50)]),
        events=[], open_size_percent=Decimal(100), exit_price=None,
        closed_at=None, activated_at=None, created_at=None,
        native_order_kind=None, native_acceptance_revision=None,
        entry_plan_terms=None, profit_stop_mode="NONE",
        profit_stop_active=False, profit_stop_price=None,
        entry_activation_price=None, notes=None,
    )
    base.update(over)
    return NS(**base)


def face(r):
    return build_channel_face_text(r, display_number=1234,
                                   channel_name="CG Test Lab Channel",
                                   channel_url="https://t.me/c/1234567890/45")


# --- 21 -----------------------------------------------------------------
def test_partial_final_all_targets_is_take_profit_not_manual():
    r = rec(status="CLOSED", open_size_percent=Decimal(0),
            exit_price=Decimal(120000),
            closed_at=datetime(2026, 12, 29, 8, 0, tzinfo=timezone.utc),
            events=[ev("TP1_HIT", {"price": 110000}),
                    ev("PARTIAL", {"price": 110000, "lifecycle_close_percent": 50, "mode": "AUTO"}),
                    ev("TP2_HIT", {"price": 120000}),
                    ev("FINAL_CLOSE", {"price": 120000, "reason": "PARTIAL_FINAL", "mode": "AUTO"})])
    text = face(r)
    assert "🏆 Closed · Take Profit" in text
    assert "Manual" not in text


def test_partial_final_without_hit_proof_is_never_manual():
    r = rec(status="CLOSED", open_size_percent=Decimal(0),
            exit_price=Decimal(108000),
            closed_at=datetime(2026, 12, 29, 8, 0, tzinfo=timezone.utc),
            events=[ev("PARTIAL", {"price": 108000, "lifecycle_close_percent": 99.95, "mode": "MANUAL"}),
                    ev("FINAL_CLOSE", {"price": 108000, "reason": "PARTIAL_FINAL", "mode": "AUTO"})])
    text = face(r)
    assert "Manual" not in text
    assert "Take Profit" not in text


def test_manual_close_still_manual():
    r = rec(status="CLOSED", open_size_percent=Decimal(0),
            exit_price=Decimal(108000),
            closed_at=datetime(2026, 12, 29, 8, 0, tzinfo=timezone.utc),
            events=[ev("FINAL_CLOSE", {"price": 108000, "reason": "MANUAL_CLOSE", "mode": "MANUAL"})])
    assert "🏁 Closed · Manual" in face(r)


# --- 25 -----------------------------------------------------------------
def test_short_notes_on_channel_face_escaped():
    r = rec(notes="اختراق <b>المقاومة</b> يؤكد الاتجاه")
    text = face(r)
    assert "│ 📝 اختراق &lt;b&gt;المقاومة&lt;/b&gt; يؤكد الاتجاه" in text


def test_long_notes_off_face_full_in_record():
    long_notes = "ملاحظة طويلة " * 40  # > 300 chars
    assert len(long_notes) > 300
    assert "ملاحظة طويلة" not in face(rec(notes=long_notes))
    assert _notes(rec(notes=long_notes)) == long_notes.strip()


def test_notes_strip_technical_lev_fragment():
    assert _notes(rec(notes="Lev: 20x | سبب الدخول واضح")) == "سبب الدخول واضح"
    assert "سبب الدخول واضح" in face(rec(notes="Lev: 20x | سبب الدخول واضح"))
    assert _notes(rec(notes="Lev: 20x")) is None
    assert _notes(rec(notes=None)) is None


# --- 20 -----------------------------------------------------------------
WRITER_EVENT_TYPES = [
    "CREATED", "CREATED_ACTIVE", "ACTIVATED", "SL_HIT", "PARTIAL",
    "PARTIAL_EXIT", "FINAL_CLOSE", "MANUAL_CLOSE", "ADMINISTRATIVE_CLOSE",
    "PENDING_CANCELLED", "INVALIDATED", "REVERSED_BEFORE_ENTRY",
    "TP_UPDATED", "SOURCE_TARGETS_UPDATED", "SOURCE_CLOSED",
    "RETRO_SETTLED", "PROFIT_STOP_HIT", "TIME_BASED_CLOSE",
    "TRACKING_STARTED", "WATCH_CONVERTED", "DATA_UPDATED",
    "ENTRY_LEG_FILLED", "EXPIRED", "LEGACY_SETTLEMENT_UNPROVEN",
    "LOGGED_DIRECT_INPUT", "MANUAL_PARTIAL_CLOSE",
    "MANUAL_PENDING_ENTRY_UPDATED", "MANUAL_STOP_MOVED_TO_BREAKEVEN",
    "PLAN_EVIDENCE_HELD", "PRIVATE_NOTICE_INTENT", "PROTECTION_UPDATED",
    "SL_UPDATED", "SOURCE_PARTIAL", "SOURCE_SL_UPDATED",
    "SOURCE_CANCELLED", "TRACKED_REMINDER_SENT",
    "WATCH_EXPIRY_WARNING_SENT", "RECOMMENDATION_AUDIT_ELIGIBLE",
    "RECOMMENDATION_AUDIT_AMENDED", "VERIFIED_REPLAY_CLOSURE",
    "VERIFIED_ORDERED_SPOT_RECONCILIATION", "AMBIGUOUS", "SL",
    "TP1_HIT", "TP2", "WATCH_TP1_HIT", "ENTRY1",
]


def test_every_writer_event_type_is_named():
    for kind in WRITER_EVENT_TYPES:
        assert event_label_ar(kind) != "حدث مسجّل", kind


def test_unknown_future_event_stays_generic():
    assert event_label_ar("SOME_FUTURE_EVENT") == "حدث مسجّل"


# --- 16 -----------------------------------------------------------------
def _basis_rec(**kw):
    base = dict(id=25, analyst_id=1, entry=Decimal("47000"),
                native_order_kind=None, native_acceptance_revision=None,
                entry_activation_price=None, order_type="LIMIT")
    base.update(kw)
    return NS(**base)


def test_limit_activation_basis_is_written_entry_not_lost():
    flags = AuditService._basis_flags(
        _basis_rec(), [ev("ACTIVATED", {"mode": "AUTO"})])
    assert flags["activation_price_flag"] == "WRITTEN_ENTRY"
    line = _basis_flags_line(flags)
    assert "أساسه سعر الدخول المكتوب" in line
    assert "غير مخزن" not in line


def test_stop_market_without_activation_price_stays_none():
    flags = AuditService._basis_flags(
        _basis_rec(order_type="STOP_MARKET"), [ev("ACTIVATED", {"mode": "AUTO"})])
    assert flags["activation_price_flag"] == "NONE"


def test_not_activated_says_so():
    flags = AuditService._basis_flags(_basis_rec(), [ev("CREATED", {})])
    assert flags["activation_price_flag"] == "NOT_ACTIVATED"
    assert "لم تُفعَّل بعد" in _basis_flags_line(flags)


def test_observed_price_absence_names_cause():
    text = _build_status_dashboard(rec(live_price=None))
    assert "لا نبضة حية حديثة" in text
    assert "تحديث السعر" in text


def test_refresh_press_fetches_timed_quote_when_stream_absent():
    from capitalguard.infrastructure.market.card_quotes import CardObservedQuote
    from capitalguard.interfaces.telegram import management_handlers as mh

    quote = CardObservedQuote(symbol="BTCUSDT", market="Futures",
                              price=Decimal("101000"), source="BINANCE_REST",
                              observed_at=datetime.now(timezone.utc))

    from capitalguard.application.services.price_service import PriceService

    class PriceSvc(PriceService):
        async def get_timed_futures_quote(self, symbol):
            assert symbol == "BTCUSDT"
            return quote

    context = NS(bot=NS(username="cg_test_lab_540_bot"),
                 bot_data={"services": {"price_service": PriceSvc()}})
    text = asyncio.run(mh._render_observed_card(context, rec(asset=NS(value='BTCUSDT')), refresh_price=True))
    assert "101,000" in text
    assert "لا نبضة حية حديثة" not in text
