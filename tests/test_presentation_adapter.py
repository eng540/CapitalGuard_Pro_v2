from capitalguard.interfaces.telegram.presentation_adapter import (
    CardAction,
    VisualCardState,
    build_batch_summary,
    build_card,
    build_single_result_card,
)


def test_build_card_is_user_facing_and_hides_operational_metadata():
    view = build_card({"asset":"BTCUSDT","side":"LONG","market":"SPOT","entry":"64200","stop_loss":"63100","targets":[{"price":"65500","percentage":50},{"price":"67000","percentage":50}]}, temporal_route="HISTORICAL_CANDIDATE", source_timestamp="2026-08-26T10:00:00+00:00", source_title="Signals", allowed_actions=["IMPORT_HISTORICAL","EDIT","DISMISS"], callback_data_factory=lambda action:f"forward:{action}")
    assert view.visual_state is VisualCardState.COMPLETE and "BTCUSDT" in view.text and "64200" in view.text and "الهدف 1" in view.text and "65500" in view.text
    plain = view.text.translate(dict.fromkeys(map(ord, "\u2066\u2069")))
    assert "شراء LONG · فوري Spot" in plain and "الهدف 1 TP1" in plain
    assert "batch_id" not in view.text and "claim_status" not in view.text and "receipt_id" not in view.text and "replay_gate" not in view.text
    assert view.actions==(CardAction.IMPORT_HISTORICAL.value,CardAction.EDIT.value,CardAction.DISMISS.value)
    assert view.reply_markup is not None
    callback_values=[button.callback_data for row in view.reply_markup.inline_keyboard for button in row]
    assert callback_values==["forward:IMPORT_HISTORICAL","forward:EDIT","forward:DISMISS"]


def test_build_card_preserves_incomplete_and_conflict_actions():
    view=build_card({"asset":"ETHUSDT","side":"SHORT","entry":None,"stop_loss":"3500","targets":[]},temporal_route="REVISION_REVIEW",internal_status="INCOMPLETE",allowed_actions=["COMPLETE_DATA","ACCEPT_TEXT","ACCEPT_IMAGE","MANUAL_ENTRY"])
    assert view.visual_state is VisualCardState.INCOMPLETE and "يحتاج استكمالًا بسيطًا" in view.text and "تعارض" not in view.text
    assert view.actions==(CardAction.COMPLETE_DATA.value,CardAction.ACCEPT_TEXT.value,CardAction.ACCEPT_IMAGE.value,CardAction.MANUAL_ENTRY.value)


def test_conflicting_provenance_forces_incomplete_without_choosing_a_source():
    view=build_card({"asset":"SOLUSDT","side":"LONG","entry":"142","stop_loss":"138","targets":["146"]},provenance={"conflict":True,"fields":{"entry":["TEXT","IMAGE"]}},allowed_actions=["ACCEPT_TEXT","ACCEPT_IMAGE","MANUAL_ENTRY"])
    assert view.visual_state is VisualCardState.INCOMPLETE and "توجد قيم متعارضة" in view.text
    buttons=[button.text for row in view.reply_markup.inline_keyboard for button in row]
    assert "اعتماد النص" in buttons and "اعتماد الصورة" in buttons


def test_unavailable_card_keeps_retry_and_does_not_offer_live_activation():
    view=build_card({"asset":"BTCUSDT","side":"LONG"},temporal_route="QUARANTINE",internal_status="PROVIDER_RETRYABLE",allowed_actions=["RETRY","MANUAL_ENTRY","ACCEPT_LIVE_REVIEW"])
    assert view.visual_state is VisualCardState.UNAVAILABLE and view.actions==(CardAction.RETRY.value,CardAction.MANUAL_ENTRY.value) and "تعذر تجهيز التوصية مؤقتًا" in view.text


def test_build_batch_summary_is_concise_and_hides_batch_identifiers():
    view=build_batch_summary({"total_records":80,"processed_records":48,"accepted_records":32,"partial_count":12,"failed_records":4,"duplicate_records":2,"source_title":"VIP Signals"},allowed_actions=["IMPORT_HISTORICAL","TRACK_ONLY","DISMISS"])
    assert "VIP Signals" in view.text and "48" in view.text and "80" in view.text and "مكتملة" in view.text and "تحتاج استكمالًا:" in view.text and "تعذر تجهيزها" in view.text and "مكررة" in view.text
    assert "batch_id" not in view.text and "receipt_id" not in view.text and "replay_gate" not in view.text
    assert view.actions==(CardAction.IMPORT_HISTORICAL.value,CardAction.TRACK_ONLY.value,CardAction.DISMISS.value)


def test_unknown_actions_are_not_rendered():
    view=build_card({"asset":"BTCUSDT"},allowed_actions=["IMPORT_HISTORICAL","UNKNOWN_INTERNAL_ACTION","DUPLICATE"])
    assert view.actions==(CardAction.IMPORT_HISTORICAL.value,) and "UNKNOWN_INTERNAL_ACTION" not in view.text


def test_build_batch_summary_shows_historical_replay_outcome():
    view=build_batch_summary({"total_records":2,"processed_records":2,"complete_records":2,"replay_status":"COMPLETED_UNVERIFIABLE","replay_completed_records":2,"replay_failed_records":0,"replay_pending_records":0})
    assert "نتيجة المحاكاة التاريخية" in view.text and "مكتملة: 2" in view.text
    assert "الإغلاق المالي" in view.text and "اكتملت المعالجة والمحاكاة التاريخية" in view.text


def test_build_batch_summary_is_count_header_and_item_card_shows_values():
    # Stage 6: the batch summary is a count header, never a sample that hides
    # items; a card for every recommendation follows it in arrival order.
    item={"asset":"ETHUSDT","side":"SHORT","market":"FUTURES","entry":"3500","stop_loss":"3600","targets":[{"price":"3400","close_percent":100}],"batch_id":99,"replay_gate":"HOLD"}
    view=build_batch_summary({"total_records":1,"processed_records":1,"complete_records":1},extracted_items=[item])
    assert "بطاقة لكل توصية تلي هذا الملخص" in view.text
    assert "ETHUSDT" not in view.text and "3500" not in view.text
    assert "batch_id" not in view.text and "replay_gate" not in view.text
    card=build_single_result_card(item,temporal_route="HISTORICAL_CANDIDATE").text
    plain=card.translate(dict.fromkeys(map(ord,"\u2066\u2069")))
    assert "ETHUSDT" in plain and "بيع SHORT" in plain and "3500" in plain
    assert "الهدف 1 TP1" in plain and "3400" in plain
    assert "batch_id" not in plain and "replay_gate" not in plain


def test_build_card_formats_source_timestamp_for_telegram():
    view=build_single_result_card({"asset":"BTCUSDT","side":"SHORT","entry":"100","stop_loss":"110","targets":[{"price":"90"}]},temporal_route="HISTORICAL_CANDIDATE",source_timestamp="2026-08-19T16:03:31+00:00")
    assert "2026-08-19 19:03 بتوقيت عدن" in view.text and "UTC" not in view.text  # F: one named zone and "16:03:31+00:00-08-2026" not in view.text


def test_build_single_result_card_shows_extraction_and_source_outcome_distinctly():
    view=build_single_result_card({"asset":"BTCUSDT","side":"LONG","entry":"88246.80","stop_loss":"87000","targets":[{"price":"89000","percentage":20},{"price":"90000","percentage":80}],"exit_price":"90000"},temporal_route="HISTORICAL_CANDIDATE",source_timestamp="2026-08-27T10:00:00+00:00",financial_outcome={"status":"REPORTED_ONLY","reported_pnl_pct":"1.76"},allowed_actions=["TRACK_ONLY"])
    assert "<b>النتيجة</b>" in view.text and "نتيجة ما عمله النظام" not in view.text and "BTCUSDT" in view.text and "88246.80" in view.text and "ادّعى المصدر نتيجة مغلقة" in view.text and "لم تُعتبر محاكاة موثقة" in view.text and "Replay" not in view.text and "1.76" in view.text
    assert "batch_id" not in view.text and "replay_gate" not in view.text


def test_build_single_result_card_labels_unverifiable_replay_truthfully():
    view=build_single_result_card({"asset":"BTCUSDT","side":"LONG","entry":"100","stop_loss":"90","targets":[{"price":"110"}]},temporal_route="HISTORICAL_CANDIDATE",replay_result={"replay_status":"COMPLETED_UNVERIFIABLE","event_count":2,"last_event":"TP1","lifecycle_status":"CLOSED_TARGETS","replay_run_ref":"HIDDEN-REF"})
    assert "الإغلاق المالي" in view.text and "تعذر التحقق الكامل من ترتيب الصفقات اللحظية" in view.text and "COMPLETED_UNVERIFIABLE" not in view.text and "HIDDEN-REF" not in view.text


def test_build_single_result_card_shows_provider_failure_as_pending_not_verified():
    view=build_single_result_card({"asset":"BTCUSDT","side":"LONG","entry":"100","stop_loss":"90","targets":[{"price":"110"}]},temporal_route="HISTORICAL_CANDIDATE",replay_result={"replay_status":"PROVIDER_UNAVAILABLE","reason":"Historical market data could not be fetched; G5 evidence was preserved."})
    assert "تعذر جلب بيانات السوق الآن؛ تم حفظ الاستخراج" in view.text and "PROVIDER_UNAVAILABLE" not in view.text and "بيانات السوق غير قابلة للتحقق" not in view.text


def test_build_single_result_card_is_still_visible_when_extraction_fails():
    view=build_single_result_card({},temporal_route="QUARANTINE",source_title="Crypto source",source_timestamp="2026-08-27T15:00:00+00:00",internal_status="FAILED",allowed_actions=["RETRY","MANUAL_ENTRY","DISMISS"])
    assert "تعذر تجهيز التوصية مؤقتًا" in view.text and "الأصل" in view.text and "إكمال البيانات" not in view.text
    assert view.actions==(CardAction.RETRY.value,CardAction.MANUAL_ENTRY.value,CardAction.DISMISS.value)


def test_complete_extraction_stays_visible_when_semantic_work_is_deferred():
    view=build_single_result_card({"asset":"BTCUSDT","side":"LONG","entry":"79625.20","stop_loss":"79000","targets":[{"price":"79800"},{"price":"80000"}]},temporal_route="HISTORICAL_CANDIDATE",internal_status="SEMANTIC_REVIEW_REQUIRED")
    assert view.visual_state is VisualCardState.COMPLETE and "تم استخراج التوصية" not in view.text and view.text.splitlines()[0].startswith("<b>BTCUSDT LONG") and "يحتاج استكمالًا بسيطًا" not in view.text and "SEMANTIC_REVIEW_REQUIRED" not in view.text and "BTCUSDT" in view.text and "79625.20" in view.text


def test_deferred_replay_explains_result_without_exposing_internal_block_reason():
    view=build_single_result_card({"asset":"BTCUSDT","side":"LONG","entry":"100","stop_loss":"90","targets":[{"price":"110"}]},temporal_route="HISTORICAL_CANDIDATE",internal_status="SEMANTIC_REVIEW_REQUIRED",replay_result={"replay_status":"BLOCKED","reason":"SEMANTIC_REVIEW_REQUIRED"})
    assert "المحاكاة التاريخية مؤجلة؛ نتيجة الاستخراج جاهزة." in view.text and "SEMANTIC_REVIEW_REQUIRED" not in view.text and "AUTO_PROGRESS_BLOCKED" not in view.text


def test_duplicate_single_card_has_an_explicit_notice_but_preserves_the_previous_replay_result():
    candidate = {"asset": "BTCUSDT", "side": "LONG", "entry": "100", "stop_loss": "90", "targets": ["110"]}
    normal = build_single_result_card(candidate)
    duplicate = build_single_result_card(candidate, replay_result={"duplicate": True, "status": "ALREADY_REGISTERED", "replay_status": "REPLAY_FAILED"})
    assert "سبق تسجيل" not in normal.text
    assert "سبق تسجيل هذه الرسالة" in duplicate.text and "لم تُنشأ توصية جديدة" in duplicate.text
    assert "تعذر إكمال المحاكاة" in duplicate.text  # previous replay failure remains honest, not hidden by duplicate badge
    assert "BTCUSDT" in duplicate.text and "110" in duplicate.text


def test_duplicate_single_card_can_use_the_canonical_resolution_even_without_progression():
    duplicate = build_single_result_card({"asset": "BTCUSDT", "_duplicate_resolution": {"status": "ALREADY_REGISTERED"}})
    assert "سبق تسجيل هذه الرسالة" in duplicate.text


def test_all_duplicate_batch_is_not_worded_as_a_registration_failure():
    view = build_batch_summary({"total_records": 28, "duplicate_records": 28, "replay_status": "ALREADY_REGISTERED"})
    assert "سبق تسجيلها من المصدر نفسه: 28" in view.text and "لم تُنشأ توصيات جديدة" in view.text
    assert "حالة المحاكاة تخص السجلات السابقة" in view.text


def test_mixed_new_and_duplicate_batch_never_claims_every_message_already_exists():
    for status in ("COMPLETED", "PARTIAL", "ALREADY_REGISTERED"):
        text = build_batch_summary({"total_records": 5, "complete_records": 3, "duplicate_records": 2, "replay_status": status}).text
        assert "كل الرسائل مسجلة" not in text
        assert "سبق تسجيلها من المصدر نفسه: 2" in text


_ZERO_NOTE = "لم يُرسل أي عنصر إلى المحاكاة"


def _zero_summary(**over):
    base = {"total_records": 5, "processed_records": 5, "complete_records": 5, "replay_status": "PARTIAL",
            "replay_completed_records": 0, "replay_failed_records": 0, "replay_pending_records": 0, "replay_cycle_completed": True}
    base.update(over)
    return base


def test_zero_eligible_note_shown_for_explicit_partial():
    text = build_batch_summary(_zero_summary()).text
    assert _ZERO_NOTE in text
    assert "اكتمل الاستخراج" in text


def test_zero_eligible_note_hidden_for_missing_or_other_status():
    for status in ("", None, "PENDING", "NOT_STARTED", "BLOCKED", "REVIEW_REQUIRED", "COMPLETED", "ALREADY_REGISTERED"):
        assert _ZERO_NOTE not in build_batch_summary(_zero_summary(replay_status=status)).text


def test_zero_eligible_note_hidden_with_duplicates_or_review():
    assert _ZERO_NOTE not in build_batch_summary(_zero_summary(duplicate_records=2)).text
    assert _ZERO_NOTE not in build_batch_summary(_zero_summary(review_required_records=1)).text


def test_zero_eligible_note_never_says_extraction_complete_on_partial_card():
    assert "اكتمل الاستخراج" not in build_batch_summary(_zero_summary(processed_records=3, complete_records=3)).text


def test_zero_eligible_incomplete_records_replace_complete_sentence():
    text = build_batch_summary(_zero_summary(complete_records=3, incomplete_records=2)).text
    assert "اكتمل الاستخراج" not in text
    assert "بعض العناصر تحتاج استكمالًا" in text


def test_zero_eligible_note_hidden_when_no_progression_cycle_completed():
    for over in ({"replay_cycle_completed": False}, {"replay_cycle_completed": None}):
        s = _zero_summary(**over)
        assert _ZERO_NOTE not in build_batch_summary(s).text
    s = _zero_summary(); del s["replay_cycle_completed"]
    assert _ZERO_NOTE not in build_batch_summary(s).text


def test_zero_eligible_note_absent_when_something_replayed():
    text = build_batch_summary(_zero_summary(replay_status="COMPLETED", replay_completed_records=5)).text
    assert _ZERO_NOTE not in text
