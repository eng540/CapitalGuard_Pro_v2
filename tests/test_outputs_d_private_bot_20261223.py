"""Package D acceptance (private bot face), section 9-D items at unit level.

Live acceptance (paste -> preview -> publish -> receipt in the live
environment) belongs to the parent after push/review/merge/deploy; here
every face contract is pinned so a regression fails before that.
"""
import re
from types import SimpleNamespace as NS

import pytest

from capitalguard.interfaces.telegram import private_face as pf
from capitalguard.interfaces.telegram import role_menu
from capitalguard.interfaces.telegram import text_signal_handler as tsh
from capitalguard.interfaces.telegram.parsers import editor_format_error, rec_format_error
from tests.test_outputs_c_review_fixes_20261223 import scene  # noqa: F401

FORBIDDEN = re.compile(r"HIMP-|hash|(?<![A-Za-z])(?:CH|AN)\d|YourChannel|معاينة موقعة")


def test_refusal_template_what_why_step_contact():
    text = pf.refusal("لم يُنشر شيء", "لا قناة مرتبطة", "اربط قناة من /link_channel", contact="المالك")
    assert "لم يُنشر شيء" in text and "السبب:" in text and "الخطوة التالية:" in text and "المالك" in text


def test_subscription_real_link_only_and_named_channel():
    text, kb = pf.subscription_refusal("قناة التحديثات", "https://t.me/realchan")
    assert "قناة التحديثات" in text and "https://t.me/realchan" in text
    assert pf.real_invite_link("https://t.me/YourChannel") is None
    text2, _ = pf.subscription_refusal(None, "https://t.me/YourChannel")
    assert "YourChannel" not in text2
    assert "قناة التحديثات" in pf.subscription_verified("قناة التحديثات")
    failed, _kb = pf.subscription_failed("قناة التحديثات")
    assert "قناة التحديثات" in failed and "الخطوة" in failed


def test_inactive_trader_admin_refusals_arabic_with_step():
    assert "الخطوة" in pf.inactive_account_refusal()
    text, kb = pf.analyst_only_refusal()
    callbacks = {b.callback_data for row in kb.inline_keyboard for b in row}
    assert callbacks == {"mgmt:hub", "upgrade:request"}
    paste, _ = pf.trader_paste_explanation()
    assert "ترقية" in paste or "الترقية" in paste
    assert "الخطوة" in pf.admin_only_refusal()
    assert "الخطوة" in pf.unknown_command_text()
    assert "الخطوة" in pf.orphan_button_text()


def test_owner_restriction_and_plan_and_read_limits_named():
    text = pf.owner_restriction_text("تدقيق القناة", "سبب معلن من المالك")
    assert "تدقيق القناة" in text and "سبب معلن من المالك" in text
    from datetime import datetime, timezone
    plan = pf.plan_limit_text("إعادة التوجيه اليومي (5/5)", datetime(2026, 12, 24, tzinfo=timezone.utc),
                              alternative="تابع من /open")
    assert "بتوقيت عدن" in plan and "/open" in plan
    read = pf.read_limit_text("5 في الدقيقة", 60, alternative="أعد التوجيه من القناة")
    assert "دقيقة" in read and "أعد التوجيه" in read


def test_waiting_and_error_faces_close_honestly():
    wait = pf.waiting_text("تجهيز النتيجة", 150)
    assert "لا تعِد الإرسال" in wait and ("دقيقتان" in wait or "دقيقة" in wait)
    assert "ولم تُنشر" in pf.error_certain_text(saved=True, published=False, step="راجع")
    uncertain = pf.error_uncertain_text(step="راجع الحالة")
    assert "مُنع التكرار" in uncertain and "مسودتك باقية" in uncertain
    assert "النسخة الاحتياطية" in pf.backup_line()


def test_help_per_role_with_example_and_methods():
    for role in ("trader", "analyst", "owner", "guest"):
        text = pf.help_text(role)
        assert "مثال" in text and not FORBIDDEN.search(text)
    assert pf.help_text("analyst") != pf.help_text("trader")
    methods = pf.CREATION_METHODS_TEXT
    for word in ("لصق", "موجّه", "محرر", "سريع", "Web"):
        assert word in methods
    assert "رسالة اختبار" in pf.channel_link_word_text()


def test_role_menus_native_and_directory_per_role():
    trader = role_menu.Menu(private=True, active=True, trader=True)
    analyst = role_menu.Menu(private=True, active=True, analyst=True)
    owner = role_menu.Menu(private=True, active=True, analyst=True, owner=True)
    guest = role_menu.Menu(private=True)
    tkeys = {c.command for c in role_menu.native_commands(trader)}
    akeys = {c.command for c in role_menu.native_commands(analyst)}
    okeys = {c.command for c in role_menu.native_commands(owner)}
    gkeys = {c.command for c in role_menu.native_commands(guest)}
    assert "newrec" in akeys and "newrec" not in tkeys
    assert "upgrade" in tkeys and "admin" in okeys and "admin" not in akeys
    assert gkeys <= {"start", "help", "commands"}
    for menu in (trader, analyst, owner):
        directory = role_menu.directory(menu)
        assert "/historical_forward_ingest" not in directory
        assert not FORBIDDEN.search(directory)
    assert "أوامر تشغيل المالك" in role_menu.directory(owner)


def test_rec_and_editor_errors_name_position_and_example():
    err = rec_format_error("BTCUSDT LONG")
    assert "مثال" in err
    err2 = editor_format_error("الأصل: BTCUSDT")
    assert "مثال" in err2 or "السطر" in err2


def test_shares_unstated_blocks_until_explicit_choice():
    preview = {"asset": "BTCUSDT", "side": "LONG", "market": "Futures",
               "entry": "97000", "stop_loss": "95500",
               "targets": [{"price": "99000"}, {"price": "101000"}]}
    assert tsh.shares_unstated(preview)
    blockers = tsh.preview_blockers(preview)
    assert any("حصص" in b for b in blockers)
    for choice in ("as_written", "equal_separate"):
        chosen = {**preview, "shares_choice": choice}
        assert not any("حصص" in b for b in tsh.preview_blockers(chosen)), choice
    # Manual alone completes nothing: the blocker stays until shares are entered.
    manual = {**preview, "shares_choice": "manual"}
    assert any("حصص" in b for b in tsh.preview_blockers(manual))
    entered = {**preview, "shares_choice": "manual",
               "targets": [{"price": "99000", "close_percent": 50},
                           {"price": "101000", "close_percent": 50}]}
    assert not any("حصص" in b for b in tsh.preview_blockers(entered))
    assert tsh.PREVIEW_TTL_SECONDS == 600


def test_preview_is_channel_face_literally():
    from capitalguard.interfaces.telegram.ui_texts import build_review_text_with_price
    draft = {"asset": "BTCUSDT", "side": "LONG", "market": "Futures",
             "order_type": "LIMIT", "entry": "97000", "stop_loss": "95500",
             "targets": [{"price": "99000", "close_percent": "50"},
                         {"price": "101000", "close_percent": "50"}]}
    text = build_review_text_with_price(draft)
    assert "معاينة واحدة" in text and "حرفياً" in text and "يُضاف عند التسليم" in text
    assert "BTCUSDT" in text and ("99000" in text or "99,000" in text) and ("101000" in text or "101,000" in text)
    assert "10 دقائق" in text
    assert not FORBIDDEN.search(text)


def test_publication_and_pin_receipts():
    ok = pf.publication_receipt(asset="BTCUSDT", side="LONG", channel_title="قناتي",
                                delivered=True, link="https://t.me/mychan/42",
                                market_entry="97010", market_delta_pct=0.01,
                                status_label="مفعّلة")
    assert "قناتي" in ok and "https://t.me/mychan/42" in ok and "+0.01%" in ok
    assert not ok.rstrip().endswith("بانتظار") and "REC" not in ok
    bad = pf.publication_receipt(asset="BTCUSDT", side="LONG", channel_title="قناتي",
                                 delivered=False, reason="رفضت القناة النشر")
    assert "قناتي" in bad and "رفضت القناة" in bad and "الخطوة" in bad
    pin = pf.activation_receipt(asset="BTCUSDT", channel_title="قناتي",
                                link="https://t.me/mychan/42", status_label="مفعّلة",
                                qualified_ref="CG-2026-0001")
    assert "قناتي" in pin and "CG-2026-0001" in pin and "https://t.me/mychan/42" in pin
    assert "حُفظت" in pin and "مراقبتها" in pin and "ثُبّتت" not in pin


def test_measurement_card_no_internal_sections_or_codes():
    from capitalguard.interfaces.telegram.measurement_card import render_result_card
    model = {"lifecycle": "OPEN", "summary_ar": "نتيجة مؤهلة: ما زالت مفتوحة",
             "availability": "PARTIAL_REALIZED_ONLY", "value": "4.75", "r_value": "0.46",
             "r_partial": True, "residual_pct": "62.50", "costs_label_ar": "قبل الرسوم",
             "axes": {"distribution": {}}, "timeline": [
                 {"event": "ENTRY", "time": "2026-12-23T00:00:00+00:00", "price": "97000"}],
             "targets": [{"n": 1, "level": "99000", "hit": True, "share_pct": "25",
                          "planned_pct": "2.06", "planned_r": "1.37", "minutes_from_entry": 90}]}
    text = render_result_card(model, detail=True)
    assert "بتوقيت عدن" in text and "UTC" not in text
    assert "<b>الحالة:</b>" not in text and "<b>المال:</b>" not in text
    assert not FORBIDDEN.search(text) and "—" not in text
    assert "المتبقي" in text


def test_read_limits_are_named_not_disguised():
    from capitalguard.interfaces.telegram import unrecognized_text as un
    assert un.RATE_PER_MINUTE == 5 and un.RATE_PER_HOUR == 60 and un.PHOTO_PER_DAY == 40
    assert "لم يُنشأ" in un.HINT_TEXT


@pytest.mark.asyncio
async def test_items_list_names_channel_status_stop_next_target():
    from capitalguard.interfaces.telegram.keyboards import build_open_recs_keyboard

    class Prices:
        async def get_cached_price(self, asset, market):
            return None

    item = NS(id=1, asset="BTCUSDT", side="LONG", market="Futures", entry="97000",
              stop_loss="95500", unified_status="ACTIVE", source_type="ANALYST_RECOMMENDATION",
              channel_title="قناتي", display_ref=None, public_ref="CG-1",
              targets=[{"price": "99000", "close_percent": "50"}],
              is_user_trade=False, plan_monitor_link_only=False)
    kb = await build_open_recs_keyboard([item], 1, Prices(), "activated")
    texts = [b.text for row in kb.inline_keyboard for b in row]
    joined = "\n".join(texts)
    assert "قناتي" in joined and "مفعّلة" in joined
    assert "95500" in joined and "99000" in joined
    empty = await build_open_recs_keyboard([], 1, Prices(), "activated")
    assert any("حوِّل" in b.text or "أنشئ" in b.text
               for row in empty.inline_keyboard for b in row)


@pytest.mark.asyncio
async def test_publish_receipt_enqueued_once_and_delivered(scene):
    # Integration with the final C box: a confirmed CREATE deposits
    # exactly one durable publish receipt for the analyst in the same
    # outbox, delivered once and never duplicated on a further sweep.
    from capitalguard.infrastructure.db.models import PublicationDelivery
    from tests.test_outputs_c_review_fixes_20261223 import (
        ANALYST_CHAT, _publish, _publish_receipt_texts)

    await _publish(scene)
    scene.db.expire_all()
    receipts = [row for row in scene.db.query(PublicationDelivery).filter_by(
        recommendation_id=scene.rec.id, telegram_channel_id=ANALYST_CHAT,
        operation='FOLLOWER_NOTICE').all()
        if (row.payload_json or {}).get('notice_kind') == 'publish_receipt']
    assert len(receipts) == 1
    assert 'نُشرت توصية BTCUSDT LONG' in receipts[0].payload_json['text']
    assert 'رابط المنشور' in receipts[0].payload_json['text']
    await scene.outbox.process_due_once()
    scene.db.expire_all()
    assert receipts[0].status == 'SENT'
    assert len(_publish_receipt_texts(scene)) == 1
    await scene.outbox.process_due_once()
    assert len(_publish_receipt_texts(scene)) == 1
