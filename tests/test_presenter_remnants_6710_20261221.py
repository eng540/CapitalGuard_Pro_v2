"""Presenter remnants 6+7+10 (post-#1054 inventory): no raw display leftovers.

6: an old reminder notice is rebuilt from the record, never re-saved verbatim
   (row number / raw ``WATCH``), and absence/closure answers are Arabic.
7: batch-summary samples name the direction bilingually, the no-Replay branch
   names the outcome status in Arabic, and summary reason codes (including
   ``RISK_UNCALCULABLE`` and unknown codes) never print raw.
10: the owner panel toast uses the Core Arabic ``status_label``; no raw
   ``VALIDATED``/``REJECTED``/``COMPLETED``/``HOLD``/``Evidence`` display.
"""
import asyncio
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

from capitalguard.application.display_presentation import (
    direction_label_ar, reason_label_ar, status_label_ar,
)
from capitalguard.interfaces.telegram import management_handlers as mh
from capitalguard.interfaces.telegram.presentation_adapter import (
    build_batch_summary, build_single_result_card,
)


def test_direction_label_bilingual_and_unknown_unavailable():
    assert direction_label_ar("LONG") == "شراء LONG"
    assert direction_label_ar("sell") == "بيع SHORT"
    assert direction_label_ar("WATCH") == "الاتجاه غير متاح"
    assert direction_label_ar(None) == "الاتجاه غير متاح"


def test_reason_label_covers_risk_uncalculable_and_unknown():
    assert "المخاطرة غير قابلة للحساب" in reason_label_ar("RISK_UNCALCULABLE")
    assert reason_label_ar("SOME_FUTURE_CODE") == "سبب غير متاح"
    assert status_label_ar("MISMATCH") == "غير مطابقة لحركة السعر"
    assert status_label_ar("VALIDATED") == "تم التحقق"
    assert status_label_ar("REJECTED") == "مرفوضة"


def test_batch_summary_sample_side_and_reason_not_raw():
    contract = {
        "inputs": {"received": 2, "breakdown": {"closed_stop": 2}, "reconciled": True, "accounted": 2},
        "outcome": {
            "denominator": {"count": 0, "excluded": {}},
            "measurable": {"count": 0, "closed_records": 2, "win": 0, "loss": 0, "breakeven": 0},
            "target_hits": {"hit": 0, "of": 0, "unjudgeable": 2},
            "not_measurable": {"RISK_UNCALCULABLE": 1, "FUTURE_CODE_X": 1},
        },
        "eligibility": {"ratios_shown": False, "min_sample": 30},
        "r_multiple": {"availability": "UNAVAILABLE", "reason": "FUTURE_R_CODE"},
    }
    view = build_batch_summary(
        {"total_records": 1, "complete_records": 1},
        extracted_items=[{"asset": "ETHUSDT", "side": "SHORT", "entry": "3500",
                          "stop_loss": "3600", "targets": [{"price": "3400"}]}],
        contract=contract,
    )
    # Stage 6: no sample row in the summary; the direction is named
    # bilingually on the per-item card that follows the count header.
    assert "بطاقة لكل توصية تلي هذا الملخص" in view.text and "ETHUSDT" not in view.text
    card = build_single_result_card(
        {"asset": "ETHUSDT", "side": "SHORT", "market": "FUTURES", "entry": "3500",
         "stop_loss": "3600", "targets": [{"price": "3400", "close_percent": 100}]},
        temporal_route="HISTORICAL_CANDIDATE").text
    plain = card.translate(dict.fromkeys(map(ord, "\u2066\u2069")))
    assert "بيع SHORT · العقود الآجلة Futures" in plain
    assert "المخاطرة غير قابلة للحساب" in view.text
    assert "سبب غير متاح" in view.text
    for raw in ("RISK_UNCALCULABLE", "FUTURE_CODE_X", "FUTURE_R_CODE"):
        assert raw not in view.text


def test_no_replay_outcome_status_arabic():
    view = build_single_result_card(
        {"asset": "BTCUSDT", "side": "LONG", "entry": "100", "stop_loss": "95",
         "targets": [{"price": "110", "close_percent": 100}]},
        financial_outcome={"status": "MISMATCH", "reported_pnl_pct": "5"},
    )
    assert "غير مطابقة لحركة السعر" in view.text
    assert "MISMATCH" not in view.text


def test_not_found_and_closed_answers_arabic():
    assert mh._user_error_text(ValueError("Not found")) == "❌ العنصر غير موجود أو لم يعد متاحاً لحسابك."
    assert mh._user_error_text(ValueError("Closed")) == "❌ العنصر مغلق؛ لم يُغيَّر شيء."
    out = mh._user_error_text(ValueError("Trade #42 not found"))
    assert "42" not in out and "not found" not in out


def _old_notice_query(prefix, acted_id, remaining_id):
    btn = lambda action, item_id, text: NS(
        callback_data=f"{prefix}:{action}:{item_id}", text=text)
    return NS(message=NS(
        text="⏰ تنبيه قديم\n#123 BTCUSDT WATCH بانتظار القرار",
        reply_markup=NS(inline_keyboard=[
            [btn("cancel", acted_id, "إلغاء #123"), btn("continue", acted_id, "متابعة WATCH")],
            [btn("cancel", remaining_id, "إلغاء #124"), btn("continue", remaining_id, "متابعة WATCH")],
        ]),
    ))


def test_old_tracked_notice_rebuilt_from_record_not_resaved():
    from capitalguard.infrastructure.db.models import UserTradeStatusEnum

    trade = NS(id=124, user_id=9, asset="ETHUSDT", side="LONG", tracking_kind="WATCH",
               status=UserTradeStatusEnum.WATCHLIST, public_ref=None,
               original_published_at=None, created_at=None)
    session = NS(get=lambda model, item_id: trade if item_id == 124 else None)
    text, keyboard = mh._tracked_reminder_refresh(
        session, NS(id=9), _old_notice_query("tracked_reminder", 123, 124), 123, "🚫 انتهت المتابعة")
    assert "#123" not in text and "#124" not in text and "WATCH" not in text
    assert "ETHUSDT" in text and "شراء LONG" in text and "المرجع غير متاح" in text
    labels = [btn.text for row in keyboard.inline_keyboard for btn in row]
    assert labels and all("#" not in label and "WATCH" not in label for label in labels)


def test_old_pending_notice_rebuilt_from_record_not_resaved():
    from capitalguard.infrastructure.db.models import RecommendationStatusEnum

    rec = NS(id=124, analyst_id=9, asset="ETHUSDT", side="SHORT", entry="3500",
             status=RecommendationStatusEnum.PENDING, public_ref=None, created_at=None)
    session = NS(get=lambda model, item_id: rec if item_id == 124 else None)
    text, keyboard = mh._pending_reminder_refresh(
        session, NS(id=9), _old_notice_query("pending_reminder", 123, 124), 123, "🚫 أُلغيت")
    assert "#123" not in text and "#124" not in text and "WATCH" not in text
    assert "ETHUSDT" in text and "بيع SHORT" in text
    labels = [btn.text for row in keyboard.inline_keyboard for btn in row]
    assert labels and all("#" not in label and "WATCH" not in label for label in labels)


def test_admin_toasts_use_arabic_status_label():
    admin = Path("frontend/client/src/pages/Admin.tsx").read_text(encoding="utf-8")
    assert "result.status_label" in admin
    assert 'result.status ?? "COMPLETED"' not in admin
    assert "في HOLD" not in admin
    assert "إدخال Evidence" not in admin and "اكتمل إدخال Evidence" not in admin
    service = Path(
        "src/capitalguard/application/services/web_command_service.py").read_text(encoding="utf-8")
    assert '"status_label": status_label_ar(batch.status)' in service


# --- Reviewer-confirmed remnants folded into this batch (2026-12-21 12:01) ---

def test_tracking_lifecycle_events_named_not_generic():
    from capitalguard.application.display_presentation import event_label_ar
    assert event_label_ar("TRACKING_STARTED") == "بدء متابعة التوصية"
    assert event_label_ar("WATCH_CONVERTED") == "تحويل المتابعة إلى صفقة شخصية"
    assert event_label_ar("TRACKING_STARTED") != event_label_ar("WATCH_CONVERTED")
    assert event_label_ar("SOME_FUTURE_EVENT") == "حدث مسجّل"


def test_owner_approval_preview_statuses_labelled_in_web_pill():
    finance_ui = Path(
        "frontend/client/src/components/finance-ui.tsx").read_text(encoding="utf-8")
    for code, label in (
        ("DRY_RUN", "فحص دون تنفيذ"), ("VALIDATED", "تم التحقق"),
        ("DUPLICATE", "مكررة"), ("REJECTED", "مرفوضة"),
        ("REJECTED_CHANNEL", "رُفضت: قناة غير مطابقة"),
        ("REJECTED_ORIGIN", "رُفضت: المنشأ غير قابل للتحقق"),
        ("REJECTED_PLAN_LIMIT", "رُفضت: بلغت حد الخطة"),
        ("REJECTED_TIMESTAMP", "رُفضت: وقت غير صالح"),
        ("INGESTED", "استُوعبت"), ("AWAITING_AI_READ", "بانتظار القراءة"),
    ):
        assert f'{code}: {{ label: "{label}"' in finance_ui, code
    # The unknown fallback stays for genuinely future states only.
    assert "حالة غير معرّفة في الواجهة" in finance_ui


def _closed_channel_rec(**kw):
    from decimal import Decimal
    base = dict(
        id=7, asset=NS(value="BTCUSDT"), side=NS(value="LONG"), market="Futures",
        live_price=None, entry=Decimal("100"), stop_loss=Decimal("95"),
        targets=NS(values=[{"price": "110", "close_percent": 100}]),
        status="CLOSED",
        events=[NS(event_type="SL_HIT", event_data={}, event_timestamp=None)],
        notes="", source_type="ANALYST_RECOMMENDATION", public_ref=None,
        display_ref=None, native_order_kind=None, entry_plan_terms=None,
        open_size_percent=Decimal("0"), leverage_x=None,
        exit_price=Decimal("95"))
    base.update(kw)
    return NS(**base)


def test_unlinked_closed_channel_card_shows_recorded_reason_exit_return():
    from capitalguard.interfaces.telegram import ui_texts as ui
    text = ui.build_channel_decision_text(
        _closed_channel_rec(), include_recorded_close=True)
    # Face 2k: reason in the state line, result on the face; exit/basis depth.
    assert "🏁 Closed" in text and "│ 🏁 <b>Result: -5.00%</b>" in text
    assert "Last Exit" not in text and "الأساس:" not in text
    # Same presenter lines in the analysis depth (unified, not copied).
    analysis = ui.build_channel_analysis_text(_closed_channel_rec())
    assert "الأساس:" in analysis  # basis lives in the analysis depth only


def test_closed_channel_card_invents_nothing_when_unrecorded_or_administrative():
    from capitalguard.interfaces.telegram import ui_texts as ui
    bare = ui.build_channel_decision_text(
        _closed_channel_rec(events=[], exit_price=None), include_recorded_close=True)
    assert "❔ Closed · Result Unproven" in bare
    assert "Result: Unproven · Exits incomplete" in bare
    assert "Last Exit" not in bare and "%" not in bare.split("Result:")[1]
    admin = ui.build_channel_decision_text(_closed_channel_rec(events=[
        NS(event_type="ADMINISTRATIVE_CLOSE", event_data={}, event_timestamp=None)]),
        include_recorded_close=True)
    assert "🗂️ Closed administratively" in admin
    assert "No market result recorded" in admin
    assert "Last Exit" not in admin and "Result:" not in admin
    # Analysis depth still declares the unavailable pieces explicitly.
    analysis = ui.build_channel_analysis_text(
        _closed_channel_rec(events=[], exit_price=None))
    assert "لا تتوفر نتيجة موثّقة في هذا السجل" in analysis
    assert "سبب الإغلاق: لا يتوفر سبب إغلاق موثّق في هذا السجل." in analysis
    assert "آخر سعر خروج مسجّل Last Exit: غير متاح" in analysis
    # Exit and return recorded but no reason event: the analysis still
    # declares the missing reason instead of staying silent about it,
    # while the clean card omits it.
    no_reason = _closed_channel_rec(events=[])
    analysis = ui.build_channel_analysis_text(no_reason)
    assert "سبب الإغلاق: لا يتوفر سبب إغلاق موثّق في هذا السجل." in analysis
    assert "آخر سعر خروج مسجّل Last Exit" in analysis
    card = ui.build_channel_decision_text(no_reason, include_recorded_close=True)
    assert "🏁 Closed\n" in card and "│ 🏁 <b>Result: -5.00%</b>" in card


def test_linked_closed_channel_card_stays_concise_close_behind_analysis():
    from capitalguard.interfaces.telegram import ui_texts as ui
    # Face 2k: result on the face linked or not; exit/basis stay in depth.
    linked = ui.build_channel_decision_text(_closed_channel_rec())
    assert "│ 🏁 <b>Result: -5.00%</b>" in linked
    for detail in ("سبب الإغلاق", "Last Exit", "الأساس:"):
        assert detail not in linked
    analysis = ui.build_channel_analysis_text(_closed_channel_rec())
    assert "سبب الإغلاق: أُغلق المتبقي بالوقف" in analysis


def test_notifier_close_details_only_when_no_analysis_link_bound():
    from capitalguard.infrastructure.notify.telegram import TelegramNotifier
    from capitalguard.interfaces.telegram.keyboards import public_channel_keyboard
    notifier = TelegramNotifier.__new__(TelegramNotifier)
    notifier._bot_username = "FixtureBot"
    notifier.card_quote_reader = None
    notifier.native_spot_card_quote_reader = None
    notifier._send_text = AsyncMock(return_value=(-100, 18))
    notifier._edit_text = AsyncMock(return_value=True)
    # Presenter-only test: identity allocation is not under test here, and the
    # real _channel_face_identity(ensure=True) opens its own session_scope()
    # and COMMITS a channel_catalog row for -100 into the shared session-scoped
    # test DB, outside db_session savepoint isolation. That leaked row broke
    # order-dependent absolute-count assertions elsewhere under
    # pytest-randomly (CI #8274: test_channel_catalog_is_canonical_and_stable
    # found 3 rows). Stub it like the transport above.
    notifier._channel_face_identity = lambda *args, **kwargs: {}
    rec = _closed_channel_rec()
    # Edit path, linked (scalar delivery bound): concise card.
    assert asyncio.run(notifier.edit_recommendation_card_by_ids(
        -100, 18, rec, scalar_delivery_id=18))
    linked = notifier._edit_text.await_args.args[2]
    assert "│ 🏁 <b>Result: -5.00%</b>" in linked and "Last Exit" not in linked
    # Edit path, unlinked legacy post: same face, result included.
    assert asyncio.run(notifier.edit_recommendation_card_by_ids(
        -100, 18, rec, scalar_delivery_id=None))
    unlinked = notifier._edit_text.await_args.args[2]
    assert "│ 🏁 <b>Result: -5.00%</b>" in unlinked and "Last Exit" not in unlinked
    # Publish path with a bound record keyboard: same face.
    keyboard = public_channel_keyboard(rec.id, "FixtureBot", scalar_delivery_id=18)
    asyncio.run(notifier.post_to_channel(-100, rec, keyboard))
    published = notifier._send_text.await_args.args[1]
    assert "│ 🏁 <b>Result: -5.00%</b>" in published and "Last Exit" not in published
    # Refresh path computes the same condition from its keyboard.
    handlers = Path(
        "src/capitalguard/interfaces/telegram/management_handlers.py").read_text(
        encoding="utf-8")
    assert "include_recorded_close=not has_analysis" in handlers
