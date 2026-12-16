"""PR B: one lifecycle result card in Core (result_card_service) rendered for Telegram bot/channel,
consuming the A1 contract: result+basis second, per-target shares, residual, planned tags, honest
availability, and the stored closed-trade card with its declared basis. No display-layer arithmetic."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from types import SimpleNamespace

from capitalguard.application.services.replay_measurement import Levels, measure, claim_from_stated, claim_verdict
from capitalguard.application.services.result_card_service import measurement_card_model, stored_result_card_model
from capitalguard.interfaces.telegram.measurement_card import measurement_card, render_result_card

T = datetime(2026, 12, 17, 11, 0, tzinfo=timezone.utc)


def ev(kind, minutes, price):
    return {"type": kind, "timestamp": T + timedelta(minutes=minutes), "price": price}


def test_partial_then_stop_card_shows_basis_close_reason_shares_and_no_residual_after_close():
    m = measure(Levels("LONG", D(100), D(90), (D(110), D(120)), (D("0.5"), D("0.5"))),
                [ev("ACTIVATED", 0, "100"), ev("TP1", 5, "110"), ev("SL", 9, "95")])
    text = measurement_card(m, shares=[50, 50])
    assert "الربح/الخسارة: <code>+2.50%</code>" in text and "الأساس: قياس من أحداث السوق المخزنة" in text
    assert "أُغلق المتبقي بالوقف" in text  # close reason beside the result, separate from the sign
    assert "TP1 <code>110.00</code>" in text and "الحصة 50%" in text and "TP2 <code>120.00</code>" in text
    assert "المتبقي:" not in text  # a stopped-out position has no residual


def test_open_partial_card_declares_residual_and_partial_r():
    m = measure(Levels("LONG", D(100), D(90), (D(110), D(120)), (D("0.5"), D("0.5"))),
                [ev("ACTIVATED", 0, "100"), ev("TP1", 5, "110")])
    text = measurement_card(m, shares=[50, 50])
    assert "(الجزء المحقق فقط)" in text and "المتبقي: <code>50.00%</code> من المركز الأصلي" in text
    assert "النتيجة للجزء المحقق فقط" in text  # short warning beside the limited result


def test_unavailable_states_render_their_exact_reason_never_a_number():
    unknown = measure(Levels("LONG", D(100), D(90), (D(110), D(120))), [ev("ACTIVATED", 0, "100"), ev("TP1", 5, "110")])
    assert "لا نتيجة: توزيع الإغلاق غير مذكور في المصدر" in measurement_card(unknown)
    invalid = measure(Levels("LONG", D(100), D(90), (D(110), D(120)), (D("0.5"), D("0.6"))),
                      [ev("ACTIVATED", 0, "100"), ev("TP1", 5, "110"), ev("TP2", 6, "120")])
    assert "لا نتيجة: نسب الإغلاق المذكورة متعارضة" in measurement_card(invalid)
    bad_price = measure(Levels("LONG", D(100), D(90), (D(110),)), [ev("ACTIVATED", 0, "100"), ev("TP1", 5, "0")])
    assert "لا نتيجة: سعر غير صالح في حدث مقبول بالمحاكاة" in measurement_card(bad_price)
    no_risk = measure(Levels("LONG", D(100), D(100), (D(110),)), [ev("ACTIVATED", 0, "100"), ev("SL", 5, "100")])
    assert "المخاطرة غير قابلة للحساب" in measurement_card(no_risk)
    not_entered = measure(Levels("LONG", D(100), D(90), (D(110),)), [])
    assert "لم يصل السعر إلى الدخول" in measurement_card(not_entered)


def test_planned_fallback_is_visible_on_timeline_targets_and_warning():
    m = measure(Levels("LONG", D(100), D(90), (D(110),)),
                [{"type": "ACTIVATED", "timestamp": T, "price": None}, ev("TP1", 5, None)])
    text = measurement_card(m, shares=[100])
    assert "(سعر مخطط)" in text and "استُخدم سعر الخطة وموسوم بأنه مخطط" in text


def test_open_fully_realized_is_stated_without_inventing_a_close():
    m = measure(Levels("LONG", D(100), D(90), (D(110), D(120), D(130)), (D("0.5"), D("0.5"), D("0"))),
                [ev("ACTIVATED", 0, "100"), ev("TP1", 5, "110"), ev("TP2", 6, "120")])
    text = measurement_card(m)
    assert "اكتمل تحقق كامل الحصص في المحاكاة" in text and "أُغلقت" not in text.split("اكتمل")[0].split("القياس:")[-1]


def test_declared_and_measured_shown_as_two_separate_numbers():
    m = measure(Levels("LONG", D(100), D(90), (D(110), D(120)), (D("0.5"), D("0.5"))),
                [ev("ACTIVATED", 0, "100"), ev("TP1", 5, "110"), ev("SL", 9, "95")])
    claim = claim_from_stated({"stated_result_pct": "12", "exit_price": None}, "90")
    text = measurement_card(m, verdict=claim_verdict(claim, m), stated_pct=claim.get("stated_pct"))
    assert "الادعاء مقابل القياس" in text and "رقمان منفصلان؛ لا يُدمجان" in text


def test_stored_closed_card_declares_its_basis_and_close_reason():
    model = stored_result_card_model(pnl_percentage="5.0000", pnl_basis="WEIGHTED_EXITS", exit_price="105",
                                     close_reason="STOP", market="Futures")
    assert model["availability"] == "MEASURED" and model["value"] == "5.00"
    assert model["basis_ar"] == "مخارج موزونة الحجم" and model["close_reason_ar"] == "أُغلق المتبقي بالوقف"
    legacy = stored_result_card_model(pnl_percentage="-2.5", pnl_basis=None, exit_price="97.5",
                                      close_reason=None, market="Futures")
    assert legacy["basis_ar"] == "سجل قديم بآخر خروج" and legacy["close_reason_ar"] is None
    breakeven = stored_result_card_model(pnl_percentage="0", pnl_basis="WEIGHTED_EXITS", exit_price="100",
                                         close_reason="STOP", market="Spot")
    assert breakeven["availability"] == "MEASURED" and breakeven["value"] == "0.00"  # a real value, never missing
    missing = stored_result_card_model(pnl_percentage=None, pnl_basis=None, exit_price=None,
                                       close_reason=None, market=None)
    assert missing["availability"] == "NO_RESULT" and missing["value"] is None


def test_live_closed_card_uses_the_core_model_for_bot_and_channel():
    from capitalguard.interfaces.telegram.ui_texts import _build_status_dashboard
    rec = SimpleNamespace(status="CLOSED", live_price=None, entry=D("100"), stop_loss=D("90"),
                          exit_price=D("105"), pnl_percentage=D("5"), pnl_basis="WEIGHTED_EXITS", market="Futures",
                          side="LONG", leverage_x=None, activated_at=T, closed_at=T + timedelta(hours=2),
                          events=[SimpleNamespace(event_type="ACTIVATED", event_data={}),
                                  SimpleNamespace(event_type="SL_HIT", event_data={"price": "105"})])
    text = _build_status_dashboard(rec)
    assert "TRADE CLOSED" in text and "عائد سعري · مخارج موزونة الحجم" in text and "أُغلق المتبقي بالوقف" in text


def test_model_carries_privacy_default_private():
    m = measure(Levels("LONG", D(100), D(90), (D(110),)), [ev("ACTIVATED", 0, "100"), ev("TP1", 5, "110")])
    assert measurement_card_model(m)["privacy"] == "private"


# --- Cross-surface parity: the same Core model feeds bot, channel and summary surfaces ---

def _closed_rec(**kw):
    from tests.test_ui_texts_html_escape import _rec
    base = dict(status=SimpleNamespace(value="CLOSED"), exit_price=D(110),
                pnl_percentage=D("10"), pnl_basis="WEIGHTED_EXITS")
    base.update(kw)
    return _rec(**base)


def test_shared_builder_closed_card_is_identical_for_bot_and_channel_and_states_basis():
    import asyncio
    from capitalguard.interfaces.telegram import ui_texts as ui
    from capitalguard.infrastructure.notify.telegram import TelegramNotifier
    rec = _closed_rec(events=[SimpleNamespace(event_type="FINAL_CLOSE", event_timestamp=T, event_data={"mode": "MANUAL", "reason": "MANUAL_CLOSE"})])
    bot_card = asyncio.run(ui.build_trade_card_text(rec, "DemoBot", raise_on_error=True))
    notifier = TelegramNotifier.__new__(TelegramNotifier)  # render path only; no bot or network
    notifier._bot_username = "DemoBot"
    channel_card = asyncio.run(notifier.render_trade_card(rec, "DemoBot", is_initial_publish=True, raise_on_error=True))
    assert channel_card == bot_card  # one card from one Core stored-result model on both surfaces
    assert "عائد سعري · مخارج موزونة الحجم" in bot_card  # stored basis declared, not recomputed in UI
    assert "أُغلقت يدوياً" in bot_card  # close reason from the record's own FINAL_CLOSE event


def test_closed_card_without_result_says_unavailable_never_zero():
    import asyncio
    from capitalguard.interfaces.telegram import ui_texts as ui
    rec = _closed_rec(pnl_percentage=None, pnl_basis=None, exit_price=None)
    card = asyncio.run(ui.build_trade_card_text(rec, "DemoBot", raise_on_error=True))
    assert "⚪" in card and "0.00%" not in card.split("TRADE CLOSED")[1].split("Exit:")[0]


def test_summary_lines_render_contract_denominator_exclusions_and_assumption():
    from capitalguard.interfaces.telegram.management_handlers import _contract_summary_lines
    report = {"aggregate_score": "1.20%", "result_contract": {
        "denominator": 4, "excluded": {"NO_RESULT": 2}, "not_capital_return": True}}
    lines = _contract_summary_lines(report)
    assert "🧮 المقام: 4 صفقة مفعلة مغلقة" in lines
    assert any("مستبعدة بلا نتيجة مقاسة: 2 (NO_RESULT: 2)" in l for l in lines)
    assert any("ليس عائد رأس مال" in l for l in lines)
    assert _contract_summary_lines({"result_contract": {}}) == []  # absent contract: nothing invented


def test_stored_and_measurement_models_share_one_renderer_semantics():
    # the stored closed-trade model and the simulation model render through the same render_result_card
    stored = stored_result_card_model(pnl_percentage=D("10"), pnl_basis="WEIGHTED_EXITS",
                                      exit_price=D(110), close_reason="MANUAL", market="Futures")
    text = render_result_card(stored)
    assert "الربح/الخسارة: <code>+10.00%</code>" in text and "مخارج موزونة الحجم" in text


def test_closed_channel_card_targets_are_fixed_arabic_numbered_lines_with_shares():
    import asyncio
    from capitalguard.interfaces.telegram import ui_texts as ui
    rec = _closed_rec(targets=SimpleNamespace(values=[{"price": "110", "close_percent": 50},
                                                      {"price": "120", "close_percent": 50}]))
    card = asyncio.run(ui.build_trade_card_text(rec, "DemoBot", raise_on_error=True))
    assert "🎯 <b>الأهداف</b>" in card
    assert "TP1: 110.000 · الحصة 50%" in card and "TP2: 120.000 · الحصة 50%" in card
    assert "allocated" not in card and "🎯 <b>TARGETS</b>" not in card  # no English target text on the shared card


# --- Owner review 154962721: close-reason truth and model-only card value ---

def _ev(event_type, minutes, data=None, eid=None):
    return SimpleNamespace(event_type=event_type, event_timestamp=T + timedelta(minutes=minutes),
                           event_data=data or {}, id=eid)


def _dashboard(rec):
    from capitalguard.interfaces.telegram.ui_texts import _build_status_dashboard
    return _build_status_dashboard(rec)


def test_close_reason_partial_target_then_manual_close_is_manual_never_all_targets():
    rec = _closed_rec(events=[_ev("TP1_HIT", 5, {"mode": "AUTO", "price": "110", "amount": 50}),
                              _ev("FINAL_CLOSE", 9, {"mode": "MANUAL", "reason": "MANUAL_CLOSE"})])
    out = _dashboard(rec)
    assert "أُغلقت يدوياً" in out and "كل الأهداف" not in out


def test_close_reason_partial_target_then_stop_is_stop():
    rec = _closed_rec(events=[_ev("TP1_HIT", 5, {"mode": "AUTO", "price": "110", "amount": 50}),
                              _ev("SL_HIT", 9, {"mode": "AUTO", "price": "95"})])
    assert "أُغلق المتبقي بالوقف" in _dashboard(rec)


def test_close_reason_documented_targets_completion_only():
    rec = _closed_rec(events=[_ev("TP1_HIT", 5, {"mode": "AUTO", "price": "110", "amount": 50}),
                              _ev("FINAL_CLOSE", 9, {"reason": "AUTO_CLOSE_FINAL_TP", "mode": "AUTO"})])
    assert "أُغلقت بتحقيق كل الأهداف" in _dashboard(rec)
    bare = _closed_rec(events=[_ev("FINAL_CLOSE", 9, {"mode": "AUTO"})])  # no documented reason
    out = _dashboard(bare)
    assert "كل الأهداف" not in out and "يدوياً" not in out and "بالوقف" not in out


def test_close_reason_last_terminal_event_wins_not_fixed_priority():
    # SL recorded first, manual final close later: the last terminal event (manual) is the reason
    rec = _closed_rec(events=[_ev("SL_HIT", 5, {"mode": "AUTO"}),
                              _ev("FINAL_CLOSE", 9, {"mode": "MANUAL", "reason": "MANUAL_CLOSE"})])
    out = _dashboard(rec)
    assert "أُغلقت يدوياً" in out and "بالوقف" not in out


def test_no_terminal_event_declares_no_reason():
    rec = _closed_rec(events=[_ev("TP1_HIT", 5, {"mode": "AUTO", "price": "110", "amount": 50})])
    out = _dashboard(rec)
    assert "عائد سعري · مخارج موزونة الحجم)" in out  # basis only, no reason segment


def test_closed_card_displays_the_model_value_and_no_result_is_explicit():
    rec = _closed_rec()  # stored pnl_percentage 10
    assert "💚 +10.00%" in _dashboard(rec)
    noresult = _closed_rec(pnl_percentage=None, pnl_basis=None, exit_price=None)
    out = _dashboard(noresult)
    assert "⚪ لا نتيجة قابلة للقياس" in out and "0.00%" not in out


def test_missing_stored_result_is_computed_in_core_with_declared_basis():
    rec = _closed_rec(pnl_percentage=None, pnl_basis=None, exit_price=D(110))  # entry 100 LONG
    out = _dashboard(rec)
    assert "💚 +10.00%" in out and "سجل قديم بآخر خروج" in out  # Core-computed, basis declared


# --- Independent review on 0e933c77: repository-mapped entities, producer-proof fixtures ---

def _orm_recommendation(**kw):
    from capitalguard.infrastructure.db.models.recommendation import Recommendation, RecommendationStatusEnum
    columns = dict(analyst_id=1, asset="BTCUSDT", side="LONG", entry=D("100"), stop_loss=D("95"),
                   targets=[{"price": "110", "close_percent": 100}],
                   status=RecommendationStatusEnum.CLOSED, exit_price=D("110"), market="Futures",
                   events=[], notes="")
    columns.update(kw)
    rec = Recommendation(**columns)
    rec.live_price = None  # plain instance attributes, not mapped columns
    rec.source_type = "ANALYST_RECOMMENDATION"
    return rec


def _orm_event(event_type, minutes, data=None):
    from capitalguard.infrastructure.db.models.recommendation import RecommendationEvent
    return RecommendationEvent(recommendation_id=9, event_type=event_type,
                               event_data=data or {}, event_timestamp=T + timedelta(minutes=minutes))


def test_native_cohort_card_uses_the_canonical_recorded_weighted_result():
    rec = _orm_recommendation(native_order_kind="LIMIT", native_acceptance_revision="rev-1",
                              events=[_orm_event("FINAL_CLOSE", 9, {"mode": "NATIVE_LIMIT", "revision": "rev-1",
                                                                    "result_basis": "WEIGHTED_EXITS",
                                                                    "weighted_price_return_pct": "5.25"})])
    out = _dashboard(rec)
    assert "💚 +5.25%" in out and "مخارج موزونة الحجم" in out  # typed Core result, not entry/exit math


def test_native_incomplete_evidence_is_no_result_never_last_exit_substitute():
    rec = _orm_recommendation(native_order_kind="LIMIT", native_acceptance_revision="rev-1",
                              events=[_orm_event("FINAL_CLOSE", 9, {"mode": "NATIVE_LIMIT", "revision": "rev-1"})])
    out = _dashboard(rec)  # entry 100, exit 110 would naively derive +10%: forbidden for native rows
    assert "⚪ لا نتيجة قابلة للقياس" in out and "+10.00%" not in out


def test_legacy_repository_row_keeps_stored_basis_and_usertrade_close_price_derives_in_core():
    from capitalguard.infrastructure.db.models.recommendation import UserTrade, UserTradeStatusEnum
    # the real Recommendation mapping has NO pnl columns: a plain legacy row derives in Core
    rec = _orm_recommendation(native_order_kind=None, native_acceptance_revision=None)
    out = _dashboard(rec)
    assert "💚 +10.00%" in out and "سجل قديم بآخر خروج" in out
    trade = UserTrade(user_id=1, public_ref="UT-9", asset="BTCUSDT", side="LONG", entry=D("100"),
                      stop_loss=D("95"), targets=[{"price": "110", "close_percent": 100}],
                      status=UserTradeStatusEnum.CLOSED, close_price=D("110"),
                      pnl_percentage=None, pnl_basis=None, open_size_percent=D("0"),
                      activated_at=T, events=[])
    trade.live_price = None
    out = _dashboard(trade)
    assert "💚 +10.00%" in out and "سجل قديم بآخر خروج" in out and "Exit: <code>110" in out


def test_targets_claim_requires_the_records_own_final_target_hit():
    # contradictory fixture: producer claims final-TP close but only TP1 of 2 ever hit
    rec = _closed_rec(targets=SimpleNamespace(values=[{"price": "110", "close_percent": 50},
                                                      {"price": "120", "close_percent": 50}]),
                      events=[_ev("TP1_HIT", 5, {"mode": "AUTO", "price": "110", "amount": 30}),
                              _ev("FINAL_CLOSE", 9, {"reason": "AUTO_CLOSE_FINAL_TP", "mode": "AUTO"})])
    out = _dashboard(rec)
    assert "كل الأهداف" not in out
    # corroborated fixture: TP2 (final) hit before the close
    rec2 = _closed_rec(targets=SimpleNamespace(values=[{"price": "110", "close_percent": 50},
                                                       {"price": "120", "close_percent": 50}]),
                       events=[_ev("TP1_HIT", 5, {"mode": "AUTO", "price": "110", "amount": 30}),
                               _ev("TP2_HIT", 7, {"mode": "AUTO", "price": "120", "amount": 50}),
                               _ev("FINAL_CLOSE", 9, {"reason": "AUTO_CLOSE_FINAL_TP", "mode": "AUTO"})])
    assert "أُغلقت بتحقيق كل الأهداف" in _dashboard(rec2)


def test_undated_events_order_by_recorded_id_after_dated_ones():
    undated_sl = SimpleNamespace(event_type="SL_HIT", event_timestamp=None, event_data={"mode": "AUTO"}, id=3)
    manual = _ev("FINAL_CLOSE", 9, {"mode": "MANUAL", "reason": "MANUAL_CLOSE"}, eid=7)
    out = _dashboard(_closed_rec(events=[manual, undated_sl]))  # list order scrambled on purpose
    assert "أُغلقت يدوياً" in out and "بالوقف" not in out


# --- Independent review round 2 (on 882a6955): actual mappings and producer payloads ---

def test_recommendation_partial_events_weight_the_result_and_auto_final_with_final_hit_is_targets():
    # Actual producer payloads: TP hits carry price only; PARTIAL carries lifecycle_close_percent;
    # the final-target close records reason AUTO_FINAL (never TP_HIT/AUTO_CLOSE_FINAL_TP).
    rec = _orm_recommendation(
        targets=[{"price": "110", "close_percent": 30}, {"price": "120", "close_percent": 70}],
        exit_price=D("120"),
        events=[_orm_event("TP1_HIT", 5, {"price": 110.0, "mode": "AUTO"}),
                _orm_event("PARTIAL", 5, {"price": 110.0, "lifecycle_close_percent": 30.0, "mode": "AUTO"}),
                _orm_event("TP2_HIT", 8, {"price": 120.0, "mode": "AUTO"}),
                _orm_event("PARTIAL", 8, {"price": 120.0, "lifecycle_close_percent": 50.0, "mode": "AUTO"}),
                _orm_event("FINAL_CLOSE", 9, {"price": 120.0, "reason": "AUTO_FINAL", "mode": "AUTO"})])
    out = _dashboard(rec)
    assert "💚 +17.00%" in out  # 30%@110 + 50%@120 + 20%@120 - never the 20.00% last-exit figure
    assert "مخارج موزونة الحجم" in out and "أُغلقت بتحقيق كل الأهداف" in out


def test_auto_final_without_the_final_target_hit_never_claims_all_targets():
    rec = _orm_recommendation(
        targets=[{"price": "110", "close_percent": 30}, {"price": "120", "close_percent": 70}],
        exit_price=D("110"),
        events=[_orm_event("TP1_HIT", 5, {"price": 110.0, "mode": "AUTO"}),
                _orm_event("PARTIAL", 5, {"price": 110.0, "lifecycle_close_percent": 30.0, "mode": "AUTO"}),
                _orm_event("FINAL_CLOSE", 9, {"price": 110.0, "reason": "AUTO_FINAL", "mode": "AUTO"})])
    out = _dashboard(rec)
    assert "💚 +10.00%" in out and "كل الأهداف" not in out


def test_actual_repository_usertrade_entity_keeps_its_stored_weighted_result():
    from capitalguard.infrastructure.db.models.recommendation import UserTrade, UserTradeStatusEnum
    from capitalguard.infrastructure.db.repository import RecommendationRepository
    trade = UserTrade(user_id=1, public_ref="UT-77", asset="BTCUSDT", side="LONG", entry=D("100"),
                      stop_loss=D("95"), targets=[{"price": "110", "close_percent": 100}],
                      status=UserTradeStatusEnum.CLOSED, close_price=D("110"),
                      pnl_percentage=D("8.5"), pnl_basis="WEIGHTED_EXITS", open_size_percent=D("0"),
                      activated_at=T)
    entity = RecommendationRepository._to_entity_from_user_trade(trade)  # the actual read model
    out = _dashboard(entity)
    assert "💚 +8.50%" in out and "مخارج موزونة الحجم" in out  # stored weighted, never derived 10.00%
    assert "Exit: <code>110" in out


def test_produced_close_reason_inventory_matches_renderer_knowledge():
    """Owner 155178312 item 3: every FINAL_CLOSE reason the producers actually emit, pinned to its
    display outcome. Producers: close_recommendation_async default MANUAL_CLOSE and its callers
    (management MANUAL/MANUAL_PRICE, alert CloseAction fallback CLOSE; strategy engine
    PROFIT_STOP_HIT/TIME_BASED_CLOSE; alert SL_HIT), the is_system allowlist (SL_HIT/TP_HIT/
    PARTIAL_FINAL/AUTO_CLOSE_FINAL_TP), and the replay/native terminal stagers (SL_HIT/AUTO_FINAL).
    A produced reason must never map to a claim without the record's own evidence."""
    from capitalguard.interfaces.telegram.ui_texts import _close_reason_of
    PINNED = {
        "MANUAL_CLOSE": "MANUAL", "MANUAL": "MANUAL", "MANUAL_PRICE": "MANUAL", "CLOSE": "MANUAL",
        "SL_HIT": "STOP",
        "TP_HIT": "CORROBORATED_TARGETS", "AUTO_CLOSE_FINAL_TP": "CORROBORATED_TARGETS",
        "AUTO_FINAL": "CORROBORATED_TARGETS",
        "PARTIAL_FINAL": "UNDECLARED", "PROFIT_STOP_HIT": "UNDECLARED", "TIME_BASED_CLOSE": "UNDECLARED",
    }

    def rendered_reason(reason, mode, final_hit):
        evs = []
        if final_hit:
            evs.append(SimpleNamespace(event_type="TP2_HIT", event_timestamp=T, id=1,
                                       event_data={"price": 120.0, "mode": "AUTO"}))
        evs.append(SimpleNamespace(event_type="FINAL_CLOSE", event_timestamp=T + timedelta(minutes=1),
                                   id=2, event_data={"reason": reason, "mode": mode}))
        rec = _closed_rec(targets=SimpleNamespace(values=[{"price": "110", "close_percent": 50},
                                                          {"price": "120", "close_percent": 50}]),
                          events=evs)
        return _close_reason_of(rec)

    for produced, klass in PINNED.items():
        mode = "MANUAL" if klass == "MANUAL" else "AUTO"
        got = rendered_reason(produced, mode, final_hit=True)
        if klass in ("MANUAL", "STOP"):
            assert got == klass, (produced, got)
        elif klass == "CORROBORATED_TARGETS":
            assert got == "TARGETS", (produced, got)
            # the same produced reason WITHOUT the record's own final-hit evidence claims nothing
            assert rendered_reason(produced, mode, final_hit=False) is None, produced
        else:
            assert got is None, (produced, got)

    # Actual persisted pairs: the is_system gate predates AUTO_FINAL/PROFIT_STOP_HIT/
    # TIME_BASED_CLOSE, so close_recommendation_async stores them with mode MANUAL.
    # The meaningful reason wins over the mode: none of them may render as a manual close.
    for auto_reason in ("AUTO_FINAL", "PROFIT_STOP_HIT", "TIME_BASED_CLOSE"):
        assert rendered_reason(auto_reason, "MANUAL", final_hit=False) is None, auto_reason
    # AUTO_FINAL with MANUAL mode and the record's own final-target hit is corroborated completion
    assert rendered_reason("AUTO_FINAL", "MANUAL", final_hit=True) == "TARGETS"
    # a bare MANUAL mode with NO recorded reason never claims a manual close (owner 155273494 rule 2)
    rec = _closed_rec(events=[SimpleNamespace(event_type="FINAL_CLOSE", event_timestamp=T, id=2,
                                              event_data={"mode": "MANUAL"})])
    assert _close_reason_of(rec) is None


# --- Independent review round 3 (on 26770d5d): full allocation and malformed evidence ---

def test_full_allocation_takes_no_zero_weight_terminal_row():
    # owner 155267798 regression (a), actual producer payloads: TP1_HIT/PARTIAL 30 then
    # TP2_HIT/PARTIAL 70 and an AUTO_FINAL close - the position is fully allocated
    rec = _orm_recommendation(
        targets=[{"price": "110", "close_percent": 30}, {"price": "120", "close_percent": 70}],
        exit_price=D("120"),
        events=[_orm_event("TP1_HIT", 5, {"price": 110.0, "mode": "AUTO"}),
                _orm_event("PARTIAL", 5, {"price": 110.0, "lifecycle_close_percent": 30.0, "mode": "AUTO"}),
                _orm_event("TP2_HIT", 8, {"price": 120.0, "mode": "AUTO"}),
                _orm_event("PARTIAL", 8, {"price": 120.0, "lifecycle_close_percent": 70.0, "mode": "AUTO"}),
                _orm_event("FINAL_CLOSE", 9, {"price": 120.0, "reason": "AUTO_FINAL", "mode": "AUTO"})])
    out = _dashboard(rec)
    assert "💚 +17.00%" in out and "مخارج موزونة الحجم" in out  # 30%*10 + 70%*20; never "لا نتيجة"
    assert "أُغلقت بتحقيق كل الأهداف" in out


def test_personal_usertrade_tp_hits_with_amounts_summing_100_yield_the_weighted_result():
    # owner 155267798 regression (b): the personal UserTrade path seals each TP*_HIT with `amount`
    from capitalguard.infrastructure.db.models.recommendation import UserTrade, UserTradeStatusEnum
    from capitalguard.infrastructure.db.models.user_trade_event import UserTradeEvent
    trade = UserTrade(user_id=1, public_ref="UT-88", asset="BTCUSDT", side="LONG", entry=D("100"),
                      stop_loss=D("95"), targets=[{"price": "110", "close_percent": 40},
                                                  {"price": "120", "close_percent": 60}],
                      status=UserTradeStatusEnum.CLOSED, close_price=D("120"),
                      pnl_percentage=None, pnl_basis=None, open_size_percent=D("0"), activated_at=T)
    trade.live_price = None
    trade.events = [
        UserTradeEvent(user_trade_id=88, event_type="TP1_HIT", event_timestamp=T,
                       event_data={"price": "110", "amount": 40.0, "mode": "AUTO"}),
        UserTradeEvent(user_trade_id=88, event_type="TP2_HIT", event_timestamp=T + timedelta(minutes=5),
                       event_data={"price": "120", "amount": 60.0, "mode": "AUTO"}),
        UserTradeEvent(user_trade_id=88, event_type="FINAL_CLOSE", event_timestamp=T + timedelta(minutes=6),
                       event_data={"price": "120", "reason": "AUTO_FINAL", "mode": "AUTO"}),
    ]
    out = _dashboard(trade)
    assert "💚 +16.00%" in out and "مخارج موزونة الحجم" in out  # 40%*10 + 60%*20; never "لا نتيجة"
    assert "أُغلقت بتحقيق كل الأهداف" in out


def test_over_100_allocation_stays_no_result_with_declared_incomplete_basis():
    # owner 155267798 regression (c): over-allocation is never normalized - PRESERVED negative
    # control (this also passed on 26770d5d; it guards the boundary, it is not a red/green fix)
    rec = _orm_recommendation(
        targets=[{"price": "110", "close_percent": 60}, {"price": "120", "close_percent": 60}],
        exit_price=D("120"),
        events=[_orm_event("PARTIAL", 5, {"price": 110.0, "lifecycle_close_percent": 60.0, "mode": "AUTO"}),
                _orm_event("PARTIAL", 8, {"price": 120.0, "lifecycle_close_percent": 60.0, "mode": "AUTO"}),
                _orm_event("FINAL_CLOSE", 9, {"price": 120.0, "reason": "AUTO_FINAL", "mode": "AUTO"})])
    out = _dashboard(rec)
    assert "⚪ لا نتيجة قابلة للقياس" in out and "+14.00%" not in out


def test_malformed_present_partial_evidence_is_no_result_never_a_substitute():
    # a PARTIAL row present but with its share missing/unparsable: malformed, not absent
    rec = _orm_recommendation(
        targets=[{"price": "110", "close_percent": 50}, {"price": "120", "close_percent": 50}],
        exit_price=D("120"),
        events=[_orm_event("PARTIAL", 5, {"price": 110.0, "mode": "AUTO"}),  # no lifecycle_close_percent
                _orm_event("FINAL_CLOSE", 9, {"price": 120.0, "reason": "AUTO_FINAL", "mode": "AUTO"})])
    out = _dashboard(rec)
    assert "⚪ لا نتيجة قابلة للقياس" in out and "+20.00%" not in out  # no derived substitute
    zero = _orm_recommendation(
        targets=[{"price": "110", "close_percent": 100}], exit_price=D("110"),
        events=[_orm_event("PARTIAL", 5, {"price": 110.0, "lifecycle_close_percent": 0, "mode": "AUTO"}),
                _orm_event("FINAL_CLOSE", 9, {"price": 110.0, "reason": "AUTO_FINAL", "mode": "AUTO"})])
    assert "⚪ لا نتيجة قابلة للقياس" in _dashboard(zero)
