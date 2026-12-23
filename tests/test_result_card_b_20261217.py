"""PR B: one lifecycle result card in Core (result_card_service) rendered for Telegram bot/channel,
consuming the A1 contract: result+basis second, per-target shares, residual, planned tags, honest
availability, and the stored closed-trade card with its declared basis. No display-layer arithmetic."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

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
    assert "الربح/الخسارة: \u2066<code>+2.50%</code>" in text and "الأساس:" not in text
    assert "أُغلق المتبقي بالوقف" in text  # close reason beside the result, separate from the sign
    assert "الهدف 1 \u2066TP1\u2069 <code>110.00</code>" in text and "الحصة 50%" in text
    assert "الهدف 2 \u2066TP2\u2069 <code>120.00</code>" in text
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
    # A stated 0% share is conflicting under the stage-1 contract (share
    # <= 0): the path runs, official money is blocked, and the card still
    # says open -- never an invented close.
    m = measure(Levels("LONG", D(100), D(90), (D(110), D(120), D(130)), (D("0.5"), D("0.5"), D("0"))),
                [ev("ACTIVATED", 0, "100"), ev("TP1", 5, "110"), ev("TP2", 6, "120")])
    assert m["shares_axis"]["status"] == "CONFLICTING" and m["pnl_pct"] is None
    text = measurement_card(m)
    assert "ما زالت مفتوحة عند نهاية النافذة" in text and "أُغلقت" not in text
    # Renderer branch: an OPEN lifecycle whose realized shares are complete
    # states completion without claiming a close.
    done = measure(Levels("LONG", D(100), D(90), (D(110), D(120)), (D("0.5"), D("0.5"))),
                   [ev("ACTIVATED", 0, "100"), ev("TP1", 5, "110"), ev("TP2", 6, "120")])
    assert done["result_contract"]["complete"] is True
    open_done = {**done, "status": "OPEN",
                 "result_contract": {**done["result_contract"], "lifecycle": "OPEN"}}
    text = measurement_card(open_done)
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
    assert "أُغلقت" in text and "مخارج موزونة الحجم" not in text and "أُغلق المتبقي بالوقف" in text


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
    assert "مخارج موزونة الحجم" not in bot_card  # basis stays in the record, clean main card
    assert "أُغلقت يدوياً" in bot_card  # close reason from the record's own FINAL_CLOSE event


def test_closed_card_without_result_says_unavailable_never_zero():
    import asyncio
    from capitalguard.interfaces.telegram import ui_texts as ui
    rec = _closed_rec(pnl_percentage=None, pnl_basis=None, exit_price=None)
    card = asyncio.run(ui.build_trade_card_text(rec, "DemoBot", raise_on_error=True))
    assert "⚪" in card and "0.00%" not in card.split("أُغلقت")[1].split("سعر الخروج:")[0]


def test_summary_lines_render_contract_denominator_exclusions_and_assumption():
    from capitalguard.interfaces.telegram.management_handlers import _contract_summary_lines
    report = {"aggregate_score": "1.20%", "result_contract": {
        "denominator": 4, "excluded": {"NO_RESULT": 2}, "not_capital_return": True}}
    lines = _contract_summary_lines(report)
    assert "🧮 المقام: 4 صفقة مفعلة مغلقة" in lines
    assert any("مستبعدة بلا نتيجة مقاسة: 2 (لا تدخل المقام)" in line for line in lines)
    assert all("NO_RESULT" not in line for line in lines)
    assert any("ليس عائد رأس مال" in l for l in lines)
    assert _contract_summary_lines({"result_contract": {}}) == []  # absent contract: nothing invented


def test_stored_and_measurement_models_share_one_renderer_semantics():
    # the stored closed-trade model and the simulation model render through the same render_result_card
    stored = stored_result_card_model(pnl_percentage=D("10"), pnl_basis="WEIGHTED_EXITS",
                                      exit_price=D(110), close_reason="MANUAL", market="Futures")
    text = render_result_card(stored)
    assert "الربح/الخسارة: \u2066<code>+10.00%</code>" in text and "مخارج موزونة الحجم" not in text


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


def _rev(targets, minutes, kind="RECOMMENDATION_AUDIT_ELIGIBLE"):
    # actual immutable revision evidence shape (recommendation_audit_evidence.py): exact terms
    return _ev(kind, minutes, {"schema": 1, "terms": {"targets": targets}})


def _orm_rev(targets, minutes, kind="RECOMMENDATION_AUDIT_ELIGIBLE"):
    return _orm_event(kind, minutes, {"schema": 1, "terms": {"targets": targets}})


def _nhit(idx, price, minutes, eid=None):
    # actual native scalar writer payload (lifecycle_service staging): TP hit with mode NATIVE_*,
    # the recorded acceptance revision, exact contract_price text and a float trigger price
    return _ev(f"TP{idx}_HIT", minutes, {"mode": "NATIVE_LIMIT", "revision": "rev-1", "sequence": idx,
                                          "venue_ts_ms": idx * 1000, "contract_price": price,
                                          "price": float(price)}, eid)


def _nid(seq=2, price="120"):
    # the identity fields the native writer shares between the final TP hit and the terminal close
    return {"mode": "NATIVE_LIMIT", "revision": "rev-1", "sequence": seq, "venue_ts_ms": seq * 1000,
            "contract_price": price}


def _native(**kw):
    return _closed_rec(native_order_kind="LIMIT", native_acceptance_revision="rev-1", **kw)


_T2 = SimpleNamespace(values=[{"price": "110", "close_percent": 50}, {"price": "120", "close_percent": 50}])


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
    rec = _native(events=[_nhit(1, "110", 5), _ev("FINAL_CLOSE", 9, {"reason": "AUTO_CLOSE_FINAL_TP", **_nid(1, "110")})])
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
    # a non-final target hit alone documents no completion and no close: no reason segment
    rec = _closed_rec(targets=SimpleNamespace(values=[{"price": "110", "close_percent": 50},
                                                      {"price": "120", "close_percent": 50}]),
                      events=[_ev("TP1_HIT", 5, {"mode": "AUTO", "price": "110", "amount": 50})])
    out = _dashboard(rec)
    assert "عائد سعري، قبل الرسوم والتمويل والانزلاق — لم تُحتسب)" in out and "مخارج موزونة" not in out  # clean card + CG-A05 costs declared


def test_closed_card_displays_the_model_value_and_no_result_is_explicit():
    rec = _closed_rec()  # stored pnl_percentage 10
    assert "💚 +10.00%" in _dashboard(rec)
    noresult = _closed_rec(pnl_percentage=None, pnl_basis=None, exit_price=None)
    out = _dashboard(noresult)
    assert "⚪ لا نتيجة قابلة للقياس" in out and "0.00%" not in out


def test_missing_stored_result_is_computed_in_core_with_declared_basis():
    rec = _closed_rec(pnl_percentage=None, pnl_basis=None, exit_price=D(110))  # entry 100 LONG
    out = _dashboard(rec)
    assert "💚 +10.00%" in out and "سجل قديم بآخر خروج" not in out  # Core-computed, basis declared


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
    assert "💚 +5.25%" in out and "مخارج موزونة الحجم" not in out  # typed Core result, not entry/exit math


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
    assert "💚 +10.00%" in out and "سجل قديم بآخر خروج" not in out
    trade = UserTrade(user_id=1, public_ref="UT-9", asset="BTCUSDT", side="LONG", entry=D("100"),
                      stop_loss=D("95"), targets=[{"price": "110", "close_percent": 100}],
                      status=UserTradeStatusEnum.CLOSED, close_price=D("110"),
                      pnl_percentage=None, pnl_basis=None, open_size_percent=D("0"),
                      activated_at=T, events=[])
    trade.live_price = None
    out = _dashboard(trade)
    assert "💚 +10.00%" in out and "سجل قديم بآخر خروج" not in out and "سعر الخروج: <code>110" in out


def test_targets_claim_requires_the_records_own_final_target_hit():
    # contradictory fixture: producer claims final-TP close but only TP1 of 2 ever hit
    rec = _native(targets=_T2, events=[_nhit(1, "110", 5),
                                       _ev("FINAL_CLOSE", 9, {"reason": "AUTO_CLOSE_FINAL_TP", **_nid()})])
    assert "كل الأهداف" not in _dashboard(rec)
    rec2 = _native(targets=_T2, events=[_nhit(1, "110", 5), _nhit(2, "120", 7),
                                        _ev("FINAL_CLOSE", 9, {"reason": "AUTO_CLOSE_FINAL_TP", **_nid()})])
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
        events=[_orm_rev([{"price": "110", "close_percent": 30}, {"price": "120", "close_percent": 70}], -1),
                _orm_event("TP1_HIT", 5, {"price": 110.0, "mode": "AUTO"}),
                _orm_event("PARTIAL", 5, {"price": 110.0, "lifecycle_close_percent": 30.0, "mode": "AUTO"}),
                _orm_event("TP2_HIT", 8, {"price": 120.0, "mode": "AUTO"}),
                _orm_event("PARTIAL", 8, {"price": 120.0, "lifecycle_close_percent": 50.0, "mode": "AUTO"}),
                _orm_event("FINAL_CLOSE", 9, {"price": 120.0, "reason": "AUTO_FINAL", "mode": "AUTO"})])
    out = _dashboard(rec)
    assert "💚 +17.00%" in out  # 30%@110 + 50%@120 + 20%@120 - never the 20.00% last-exit figure
    assert "مخارج موزونة الحجم" not in out and "كل الأهداف" not in out  # legacy hit carries no revision: withheld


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
    assert "💚 +8.50%" in out and "مخارج موزونة الحجم" not in out  # stored weighted, never derived 10.00%
    assert "سعر الخروج: <code>110" in out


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
    # persisted terminal EVENT types without a FINAL_CLOSE payload (source mirror + retro settlement):
    # documented, terminal, and undeclared - the writer-flow and mirror tests pin their real shapes
    for etype in ("SOURCE_CLOSED", "RETRO_SETTLED"):
        rec = _closed_rec(events=[SimpleNamespace(event_type=etype, event_timestamp=T, id=2,
                                                  event_data={"mode": "AUTO", "reason": "SOURCE"})])
        assert _close_reason_of(rec) is None, etype

    def rendered_reason(reason, mode, final_hit):
        evs = []
        if final_hit:
            evs += [_nhit(1, "110", -2, 1), _nhit(2, "120", -1, 2)]
        evs.append(SimpleNamespace(event_type="FINAL_CLOSE", event_timestamp=T + timedelta(minutes=1),
                                   id=3, event_data={"reason": reason, "mode": mode, **({"revision": "rev-1", "sequence": 2, "venue_ts_ms": 2000,
                                                               "contract_price": "120"} if final_hit else {})}))
        rec = _native(targets=_T2, events=evs)
        return _close_reason_of(rec)

    for produced, klass in PINNED.items():
        mode = "MANUAL" if klass == "MANUAL" else "NATIVE_LIMIT"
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
    # a terminal whose mode differs from the native hit identity proves nothing (native writer records NATIVE_* on both)
    assert rendered_reason("AUTO_FINAL", "MANUAL", final_hit=True) is None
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
        events=[_orm_rev([{"price": "110", "close_percent": 30}, {"price": "120", "close_percent": 70}], -1),
                _orm_event("TP1_HIT", 5, {"price": 110.0, "mode": "AUTO"}),
                _orm_event("PARTIAL", 5, {"price": 110.0, "lifecycle_close_percent": 30.0, "mode": "AUTO"}),
                _orm_event("TP2_HIT", 8, {"price": 120.0, "mode": "AUTO"}),
                _orm_event("PARTIAL", 8, {"price": 120.0, "lifecycle_close_percent": 70.0, "mode": "AUTO"}),
                _orm_event("FINAL_CLOSE", 9, {"price": 120.0, "reason": "AUTO_FINAL", "mode": "AUTO"})])
    out = _dashboard(rec)
    assert "💚 +17.00%" in out and "مخارج موزونة الحجم" not in out  # 30%*10 + 70%*20; never "لا نتيجة"
    assert "كل الأهداف" not in out  # legacy: withheld


@pytest.mark.asyncio
async def test_personal_usertrade_actual_final_target_writer_flow(db_session, monkeypatch):
    """Actual writer -> repository -> mapper -> render (no injected events): the real final-target
    writer (process_user_trade_tp_hit_event) emits TP*_HIT with `amount`, NO FINAL_CLOSE event,
    and persists the weighted result. The card shows that weighted result with its basis."""
    from contextlib import nullcontext
    from unittest.mock import AsyncMock, MagicMock
    from capitalguard.application.services import lifecycle_service as lifecycle_module
    from capitalguard.application.services.lifecycle_service import LifecycleService
    from capitalguard.infrastructure.db.models import UserTrade, UserTradeStatus
    from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository

    service = LifecycleService(repo=RecommendationRepository(), notifier=MagicMock())
    service._notify_user_trade_update = AsyncMock()
    async def _cad(session, obj, rebuild_alerts=True):
        session.commit()
    service._commit_and_dispatch = AsyncMock(side_effect=_cad)
    service.alert_service = None
    monkeypatch.setattr(lifecycle_module, "session_scope", lambda: nullcontext(db_session))

    user = UserRepository(db_session).find_or_create(telegram_id=93107, first_name="B")
    user.is_active = True
    trade = UserTrade(user_id=user.id, asset="BTCUSDT", side="LONG", entry=D("100"),
                      stop_loss=D("95"),
                      targets=[{"price": "110", "close_percent": 40.0},
                               {"price": "120", "close_percent": 60.0}],
                      status=UserTradeStatus.ACTIVATED)
    db_session.add(trade)
    db_session.commit()
    await service.process_user_trade_tp_hit_event(trade.id, 1, D("110"))
    await service.process_user_trade_tp_hit_event(trade.id, 2, D("120"))  # final target: closes the trade
    db_session.expire_all()
    stored = db_session.query(UserTrade).filter(UserTrade.id == trade.id).one()
    assert stored.status == UserTradeStatus.CLOSED
    assert [e.event_type for e in stored.events] == ["TP1_HIT", "TP2_HIT"]  # no FINAL_CLOSE is written
    assert str(stored.pnl_percentage) == "16.0000" and stored.pnl_basis == "WEIGHTED_EXITS"

    # the test database is SQLite, which drops tzinfo; production PostgreSQL timestamptz returns aware
    # datetimes. Restore awareness (UTC) on the loaded rows, in memory only, to mirror production.
    naive_card = _dashboard(RecommendationRepository._to_entity_from_user_trade(stored))
    assert "كل الأهداف" not in naive_card if stored.events[0].event_timestamp.tzinfo is None else True
    for _e in stored.events:
        if _e.event_timestamp.tzinfo is None:
            _e.event_timestamp = _e.event_timestamp.replace(tzinfo=timezone.utc)
    entity = RecommendationRepository._to_entity_from_user_trade(stored)  # the actual read model
    out = _dashboard(entity)
    assert "💚 +16.00%" in out and "مخارج موزونة الحجم" not in out  # weighted, never "لا نتيجة"
    # the targets claim comes from the record alone (last TP hit + CLOSED), no FINAL_CLOSE exists
    assert "أُغلقت بتحقيق كل الأهداف" in _dashboard(stored)
    assert "أُغلقت بتحقيق كل الأهداف" in out  # and it survives the actual mapped read path


def test_malformed_personal_tp_accounting_is_no_result_never_a_substitute():
    # a personal UserTrade TP*_HIT without `amount` is malformed accounting, not a milestone
    from capitalguard.infrastructure.db.models.recommendation import UserTrade, UserTradeStatusEnum
    from capitalguard.infrastructure.db.models.user_trade_event import UserTradeEvent
    trade = UserTrade(user_id=1, public_ref="UT-89", asset="BTCUSDT", side="LONG", entry=D("100"),
                      stop_loss=D("95"), targets=[{"price": "110", "close_percent": 100}],
                      status=UserTradeStatusEnum.CLOSED, close_price=D("110"),
                      pnl_percentage=None, pnl_basis=None, open_size_percent=D("0"), activated_at=T)
    trade.live_price = None
    trade.events = [UserTradeEvent(user_trade_id=89, event_type="TP1_HIT", event_timestamp=T,
                                   event_data={"price": "110", "mode": "AUTO"})]  # amount missing
    out = _dashboard(trade)
    assert "⚪ لا نتيجة قابلة للقياس" in out and "+10.00%" not in out  # no derived substitute


def test_099_95_completes_via_the_real_remainder_row():
    # owner 155385741 item 3: a 99.95 sum is completed BY the remainder row to a weighted result
    # (30%*10 + 69.95%*20 + 0.05%*20 = 17.00); on 20531d4b this case was NO_RESULT
    rec = _orm_recommendation(
        targets=[{"price": "110", "close_percent": 30}, {"price": "120", "close_percent": 70}],
        exit_price=D("120"),
        events=[_orm_event("PARTIAL", 5, {"price": 110.0, "lifecycle_close_percent": 30.0, "mode": "AUTO"}),
                _orm_event("PARTIAL", 8, {"price": 120.0, "lifecycle_close_percent": 69.95, "mode": "AUTO"}),
                _orm_event("FINAL_CLOSE", 9, {"price": 120.0, "reason": "AUTO_FINAL", "mode": "AUTO"})])
    out = _dashboard(rec)
    assert "💚 +17.00%" in out and "مخارج موزونة الحجم" not in out


def test_boundary_100_takes_no_row_and_over_100_stays_no_result():
    base = dict(targets=[{"price": "110", "close_percent": 100}], exit_price=D("110"),
                events=None)
    def rec_with(pct):
        return _orm_recommendation(**{**base, "events": [
            _orm_event("PARTIAL", 5, {"price": 110.0, "lifecycle_close_percent": pct, "mode": "AUTO"}),
            _orm_event("FINAL_CLOSE", 9, {"price": 110.0, "reason": "AUTO_FINAL", "mode": "AUTO"})]})
    full = _dashboard(rec_with(100.0))   # exactly 100: no row, weighted
    assert "💚 +10.00%" in full
    for over in (100.04, 130.0):          # any over-100: NO_RESULT, never normalized
        out = _dashboard(rec_with(over))
        assert "⚪ لا نتيجة قابلة للقياس" in out and "+10.00%" not in out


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


# --- Owner 155385741 item 1: the remaining four actual UserTrade close paths, writer->card ---

def _lc_service(monkeypatch, db_session):
    from contextlib import nullcontext
    from unittest.mock import AsyncMock, MagicMock
    from capitalguard.application.services import lifecycle_service as lifecycle_module
    from capitalguard.application.services.lifecycle_service import LifecycleService
    from capitalguard.infrastructure.db.repository import RecommendationRepository
    service = LifecycleService(repo=RecommendationRepository(), notifier=MagicMock())
    service._notify_user_trade_update = AsyncMock()
    service._notify_trade_event = AsyncMock()
    async def _cad(session, obj, rebuild_alerts=True):
        session.commit()
    service._commit_and_dispatch = AsyncMock(side_effect=_cad)
    service.alert_service = None
    monkeypatch.setattr(lifecycle_module, "session_scope", lambda: nullcontext(db_session))
    return service


def _personal(db_session, telegram_id, targets, status=None):
    from capitalguard.infrastructure.db.models import UserTrade, UserTradeStatus
    from capitalguard.infrastructure.db.repository import UserRepository
    user = UserRepository(db_session).find_or_create(telegram_id=telegram_id, first_name="B")
    user.is_active = True
    trade = UserTrade(user_id=user.id, asset="BTCUSDT", side="LONG", entry=D("100"),
                      stop_loss=D("95"), targets=targets,
                      status=status or UserTradeStatus.ACTIVATED)
    db_session.add(trade)
    db_session.commit()
    return trade


@pytest.mark.asyncio
async def test_path_sl_after_partial_counts_each_share_once(db_session, monkeypatch):
    service = _lc_service(monkeypatch, db_session)
    from capitalguard.infrastructure.db.repository import RecommendationRepository
    trade = _personal(db_session, 94101, [{"price": "110", "close_percent": 50.0},
                                          {"price": "120", "close_percent": 50.0}])
    await service.process_user_trade_tp_hit_event(trade.id, 1, D("110"))
    await service.process_user_trade_sl_hit_event(trade.id, D("95"))
    db_session.expire_all()
    from capitalguard.infrastructure.db.models import UserTrade
    stored = db_session.query(UserTrade).filter(UserTrade.id == trade.id).one()
    assert str(stored.pnl_percentage) == "2.5000" and stored.pnl_basis == "WEIGHTED_EXITS"  # 50%*10 + 50%*(-5)
    out = _dashboard(RecommendationRepository._to_entity_from_user_trade(stored))
    assert "💚 +2.50%" in out and "مخارج موزونة الحجم" not in out and "أُغلق المتبقي بالوقف" in out


@pytest.mark.asyncio
async def test_path_manual_close_after_partials_counts_each_share_once(db_session, monkeypatch):
    service = _lc_service(monkeypatch, db_session)
    from capitalguard.infrastructure.db.repository import RecommendationRepository
    trade = _personal(db_session, 94102, [{"price": "110", "close_percent": 50.0},
                                          {"price": "120", "close_percent": 50.0}])
    await service.process_user_trade_tp_hit_event(trade.id, 1, D("110"))
    await service.close_user_trade_async("94102", trade.id, D("112"), db_session)
    db_session.expire_all()
    from capitalguard.infrastructure.db.models import UserTrade
    stored = db_session.query(UserTrade).filter(UserTrade.id == trade.id).one()
    assert str(stored.pnl_percentage) == "11.0000" and stored.pnl_basis == "WEIGHTED_EXITS"  # 50%*10 + 50%*12
    out = _dashboard(RecommendationRepository._to_entity_from_user_trade(stored))
    assert "💚 +11.00%" in out and "مخارج موزونة الحجم" not in out and "أُغلقت يدوياً" in out


@pytest.mark.asyncio
async def test_path_source_partial_then_source_closed_mirror_counts_once(db_session, monkeypatch):
    service = _lc_service(monkeypatch, db_session)
    from capitalguard.infrastructure.db.models import UserTrade, UserTradeStatus
    from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository
    from capitalguard.infrastructure.db.models.recommendation import Recommendation, RecommendationStatusEnum
    analyst = UserRepository(db_session).find_or_create(telegram_id=94103, first_name="A")
    rec = Recommendation(analyst_id=analyst.id, asset="BTCUSDT", side="LONG", entry=D("100"),
                         stop_loss=D("95"), targets=[{"price": "110", "close_percent": 50},
                                                     {"price": "120", "close_percent": 50}],
                         status=RecommendationStatusEnum.ACTIVE, market="Futures")
    db_session.add(rec)
    db_session.commit()
    trader = UserRepository(db_session).find_or_create(telegram_id=94104, first_name="T")
    tracked = UserTrade(user_id=trader.id, asset="BTCUSDT", side="LONG", entry=D("100"),
                        stop_loss=D("95"), targets=[{"price": "110", "close_percent": 50},
                                                    {"price": "120", "close_percent": 50}],
                        status=UserTradeStatus.ACTIVATED, activated_at=T,
                        source_recommendation_id=rec.id, source_type="TRACKED_RECOMMENDATION")
    db_session.add(tracked)
    db_session.commit()
    await service._sync_tracked_trades_from_recommendation(
        db_session, rec, "SOURCE_PARTIAL", {"price": "110", "lifecycle_close_percent": 50.0, "mode": "AUTO"})
    db_session.commit()  # _sync runs inside the caller's transaction in production
    await service._sync_tracked_trades_from_recommendation(
        db_session, rec, "SOURCE_CLOSED", {"price": "120", "mode": "AUTO"})
    db_session.commit()
    db_session.expire_all()
    stored = db_session.query(UserTrade).filter(UserTrade.id == tracked.id).one()
    assert str(stored.pnl_percentage) == "15.0000" and stored.pnl_basis == "WEIGHTED_EXITS"  # 50%*10 + 50%*20
    out = _dashboard(RecommendationRepository._to_entity_from_user_trade(stored))
    assert "💚 +15.00%" in out and "مخارج موزونة الحجم" not in out


@pytest.mark.asyncio
async def test_path_retro_settlement_counts_each_share_once(db_session, monkeypatch):
    service = _lc_service(monkeypatch, db_session)
    from capitalguard.infrastructure.db.models import UserTrade, UserTradeStatus
    from capitalguard.infrastructure.db.repository import RecommendationRepository
    trade = _personal(db_session, 94105, [{"price": "110", "close_percent": 40.0},
                                          {"price": "120", "close_percent": 60.0}],
                      status=UserTradeStatus.PENDING_ACTIVATION)
    result = await service.settle_retro_user_trade(
        trade.id, D("120"), T + timedelta(minutes=9), "M3 retro test",
        tps=[{"index": 1, "price": "110", "at": T + timedelta(minutes=5)},
             {"index": 2, "price": "120", "at": T + timedelta(minutes=8)}],
        entry={"at": T, "price": "100"})
    assert result == "CLOSED"
    db_session.expire_all()
    stored = db_session.query(UserTrade).filter(UserTrade.id == trade.id).one()
    assert str(stored.pnl_percentage) == "16.0000" and stored.pnl_basis == "WEIGHTED_EXITS"  # 40%*10 + 60%*20
    out = _dashboard(RecommendationRepository._to_entity_from_user_trade(stored))
    assert "💚 +16.00%" in out and "مخارج موزونة الحجم" not in out


# --- Independent review on 38db8e47: hits bound to current terms by recorded price ---

def test_stale_same_count_hit_with_different_price_proves_nothing():
    # old revision's TP2_HIT at 120; targets edited same-count to a 130 final; trade CLOSED with no
    # terminal event: the stale hit must not corroborate an all-targets claim (fail closed)
    rec = _closed_rec(targets=SimpleNamespace(values=[{"price": "110", "close_percent": 50},
                                                      {"price": "130", "close_percent": 50}]),
                      events=[_ev("TP1_HIT", 5, {"mode": "AUTO", "price": "110", "amount": 50}),
                              _ev("TP2_HIT", 7, {"mode": "AUTO", "price": "120", "amount": 50})])
    assert "كل الأهداف" not in _dashboard(rec)


def test_final_close_claim_with_stale_hit_price_is_not_corroborated():
    rec = _closed_rec(targets=SimpleNamespace(values=[{"price": "110", "close_percent": 50},
                                                      {"price": "130", "close_percent": 50}]),
                      events=[_ev("TP1_HIT", 5, {"mode": "AUTO", "price": "110", "amount": 50}),
                              _ev("TP2_HIT", 7, {"mode": "AUTO", "price": "120", "amount": 50}),
                              _ev("FINAL_CLOSE", 9, {"reason": "AUTO_CLOSE_FINAL_TP", "mode": "AUTO"})])
    assert "كل الأهداف" not in _dashboard(rec)


def test_hit_without_recorded_price_cannot_corroborate():
    rec = _closed_rec(targets=SimpleNamespace(values=[{"price": "110", "close_percent": 50},
                                                      {"price": "120", "close_percent": 50}]),
                      events=[_ev("TP1_HIT", 5, {"mode": "AUTO", "price": "110", "amount": 50}),
                              _ev("TP2_HIT", 7, {"mode": "AUTO", "amount": 50}),
                              _ev("FINAL_CLOSE", 9, {"reason": "AUTO_CLOSE_FINAL_TP", "mode": "AUTO"})])
    assert "كل الأهداف" not in _dashboard(rec)


def test_native_price_bound_final_hit_corroborates():
    rec = _native(targets=_T2, events=[_nhit(1, "110", 5), _nhit(2, "120", 7),
                                       _ev("FINAL_CLOSE", 9, {"reason": "AUTO_FINAL", **_nid()})])
    assert "أُغلقت بتحقيق كل الأهداف" in _dashboard(rec)


def test_native_same_transaction_tie_uses_recorded_flush_order():
    # the native writer stages the final TP hit and FINAL_CLOSE in one transaction: same instant,
    # hit written first (lower id) - accepted for the native writer only
    rec = _native(targets=_T2, events=[_nhit(1, "110", 5, 1), _nhit(2, "120", 9, 2),
                                       _ev("FINAL_CLOSE", 9, {"reason": "AUTO_FINAL", **_nid()}, 3)])
    assert "أُغلقت بتحقيق كل الأهداف" in _dashboard(rec)
    flipped = _native(targets=_T2, events=[_nhit(1, "110", 5, 1), _nhit(2, "120", 9, 4),
                                           _ev("FINAL_CLOSE", 9, {"reason": "AUTO_FINAL", **_nid()}, 3)])
    assert "كل الأهداف" not in _dashboard(flipped)


def test_native_hit_with_other_revision_or_other_contract_price_proves_nothing():
    other_rev = {"mode": "NATIVE_LIMIT", "revision": "rev-0", "contract_price": "110", "price": 110.0}
    rec = _native(targets=_T2, events=[_ev("TP1_HIT", 5, other_rev), _nhit(2, "120", 7),
                                       _ev("FINAL_CLOSE", 9, {"reason": "AUTO_FINAL", **_nid()})])
    assert "كل الأهداف" not in _dashboard(rec)
    moved = _native(targets=SimpleNamespace(values=[{"price": "110", "close_percent": 50},
                                                    {"price": "125", "close_percent": 50}]),
                    events=[_nhit(1, "110", 5), _nhit(2, "120", 7),
                            _ev("FINAL_CLOSE", 9, {"reason": "AUTO_FINAL", **_nid()})])
    assert "كل الأهداف" not in _dashboard(moved)


def test_native_edit_marker_withholds_claim():
    rec = _native(targets=_T2, events=[_nhit(1, "110", 5), _ev("TP_UPDATED", 6, {"mode": "MANUAL"}), _nhit(2, "120", 7),
                                       _ev("FINAL_CLOSE", 9, {"reason": "AUTO_FINAL", **_nid()})])
    assert "كل الأهداف" not in _dashboard(rec)


def test_ordinary_legacy_recommendation_never_claims_all_targets_value_and_reason_kept():
    # real legacy payload: float trigger price + mode only; no revision, no share
    rec = _closed_rec(targets=_T2, events=[_ev("TP1_HIT", 5, {"mode": "AUTO", "price": 110.0}),
                                           _ev("TP2_HIT", 7, {"mode": "AUTO", "price": 120.0}),
                                           _ev("FINAL_CLOSE", 9, {"reason": "AUTO_FINAL", "mode": "AUTO"})])
    out = _dashboard(rec)
    assert "كل الأهداف" not in out and "💚 +10.00%" in out
    manual = _closed_rec(targets=_T2, events=[_ev("TP1_HIT", 5, {"mode": "AUTO", "price": 110.0}),
                                              _ev("FINAL_CLOSE", 9, {"reason": "MANUAL_CLOSE", "mode": "MANUAL"})])
    assert "أُغلقت يدوياً" in _dashboard(manual)  # known non-target reason preserved


def test_linked_personal_copy_never_claims_all_targets():
    # linked copy (mutable terms): source id present; exact string hits are not enough
    rec = _closed_rec(targets=_T2, record_family="USER_TRADE", close_price=D("120"), source_recommendation_id=5,
                      events=[_ev("TP1_HIT", 5, {"mode": "AUTO", "price": "110", "amount": 50}),
                              _ev("TP2_HIT", 7, {"mode": "AUTO", "price": "120", "amount": 50})])
    assert "كل الأهداف" not in _dashboard(rec)


def test_unlinked_personal_exact_hits_claim_and_near_miss_or_float_does_not():
    ok = _closed_rec(targets=_T2, record_family="USER_TRADE", close_price=D("120"), source_recommendation_id=None,
                     events=[_ev("TP1_HIT", 5, {"mode": "AUTO", "price": "110", "amount": 50}),
                             _ev("TP2_HIT", 7, {"mode": "AUTO", "price": "120", "amount": 50})])
    assert "أُغلقت بتحقيق كل الأهداف" in _dashboard(ok)
    near = _closed_rec(targets=_T2, record_family="USER_TRADE", close_price=D("120"),
                       events=[_ev("TP1_HIT", 5, {"mode": "AUTO", "price": "110.000000001", "amount": 50}),
                               _ev("TP2_HIT", 7, {"mode": "AUTO", "price": "120", "amount": 50})])
    assert "كل الأهداف" not in _dashboard(near)
    flt = _closed_rec(targets=_T2, record_family="USER_TRADE", close_price=D("120"),
                      events=[_ev("TP1_HIT", 5, {"mode": "AUTO", "price": 110.0, "amount": 50}),
                              _ev("TP2_HIT", 7, {"mode": "AUTO", "price": "120", "amount": 50})])
    assert "كل الأهداف" not in _dashboard(flt)


def test_hit_recorded_after_the_first_terminal_is_not_corroboration():
    rec = _native(targets=_T2, events=[_nhit(1, "110", 5),
                                       _ev("FINAL_CLOSE", 9, {"reason": "AUTO_FINAL", **_nid()}),
                                       _nhit(2, "120", 12)])
    assert "كل الأهداف" not in _dashboard(rec)


def test_two_terminals_conflict_withholds_completion_but_keeps_last_reason_policy():
    rec = _native(targets=_T2, events=[_nhit(1, "110", 5), _nhit(2, "120", 7),
                                       _ev("FINAL_CLOSE", 9, {"reason": "AUTO_FINAL", **_nid()}),
                                       _ev("FINAL_CLOSE", 11, {"reason": "AUTO_FINAL", **_nid()})])
    assert "كل الأهداف" not in _dashboard(rec)
    stop = _native(targets=_T2, events=[_nhit(1, "110", 5), _nhit(2, "120", 7),
                                        _ev("FINAL_CLOSE", 9, {"reason": "AUTO_FINAL", **_nid()}),
                                        _ev("SL_HIT", 11, {"mode": "AUTO", "price": "95"})])
    assert "كل الأهداف" not in _dashboard(stop) and "بالوقف" in _dashboard(stop)


def test_chronology_naive_undated_and_mixed_offset():
    undated = _native(targets=_T2, events=[_nhit(1, "110", 5),
                                           SimpleNamespace(event_type="TP2_HIT", event_timestamp=None, id=3,
                                                           event_data={"mode": "NATIVE_LIMIT", "revision": "rev-1", "contract_price": "120"}),
                                           _ev("FINAL_CLOSE", 9, {"reason": "AUTO_FINAL", **_nid()})])
    assert "كل الأهداف" not in _dashboard(undated)
    naive_hit = _nhit(2, "120", 7)
    naive_hit.event_timestamp = naive_hit.event_timestamp.replace(tzinfo=None)
    naive = _native(targets=_T2, events=[_nhit(1, "110", 5), naive_hit,
                                         _ev("FINAL_CLOSE", 9, {"reason": "AUTO_FINAL", **_nid()})])
    assert "كل الأهداف" not in _dashboard(naive)
    # a hit at 11:20 UTC written as +03:00 wall time 14:20 is AFTER a 11:10 UTC terminal, however it sorts as text
    late = _nhit(2, "120", 0)
    late.event_timestamp = datetime(2026, 12, 17, 14, 20, tzinfo=timezone(timedelta(hours=3)))
    mixed = _native(targets=_T2, events=[_nhit(1, "110", 5),
                                         _ev("FINAL_CLOSE", 10, {"reason": "AUTO_FINAL", **_nid()}), late])
    assert "كل الأهداف" not in _dashboard(mixed)


def test_native_orm_recommendation_final_target_payload_shape_claims_and_legacy_orm_does_not():
    # ORM Recommendation (the actual mapped row type) carrying the native scalar writer's payload
    # shapes (lifecycle_service native exit staging: TP hit with NATIVE_*, revision, contract_price;
    # FINAL_CLOSE AUTO_FINAL with the weighted accounting). Payload-shape mirror, not a writer run.
    tg = [{"price": "110", "close_percent": 30}, {"price": "120", "close_percent": 70}]
    acct = {"result_basis": "WEIGHTED_EXITS", "weighted_price_return_pct": "17.0000"}
    native_hit = lambda i, price, m: _orm_event(f"TP{i}_HIT", m, {"mode": "NATIVE_LIMIT", "revision": "rev-1",
                                                                   "contract_price": price, "price": float(price), "sequence": i, "venue_ts_ms": i * 1000})
    evs = [native_hit(1, "110", 5), native_hit(2, "120", 8),
           _orm_event("FINAL_CLOSE", 9, {"mode": "NATIVE_LIMIT", "revision": "rev-1", "reason": "AUTO_FINAL", "sequence": 2, "venue_ts_ms": 2000, "contract_price": "120", **acct})]
    rec = _orm_recommendation(native_order_kind="LIMIT", native_acceptance_revision="rev-1", targets=tg,
                              exit_price=D("120"), events=evs)
    out = _dashboard(rec)
    assert "أُغلقت بتحقيق كل الأهداف" in out
    legacy = _orm_recommendation(targets=tg, exit_price=D("120"), events=[
        _orm_event("TP1_HIT", 5, {"price": 110.0, "mode": "AUTO"}), _orm_event("TP2_HIT", 8, {"price": 120.0, "mode": "AUTO"}),
        _orm_event("FINAL_CLOSE", 9, {"price": 120.0, "reason": "AUTO_FINAL", "mode": "AUTO"})])
    assert "كل الأهداف" not in _dashboard(legacy)


def _audit(minutes, targets, kind="RECOMMENDATION_AUDIT_ELIGIBLE"):
    # actual audit row shape: exact terms, price AND close_percent per target (recommendation_audit_evidence.py)
    return _ev(kind, minutes, {"schema": 1, "terms": {"targets": targets}})


_TERMS2 = [{"price": "110", "close_percent": "50"}, {"price": "120", "close_percent": "50"}]


def _legacy(events):
    return _closed_rec(targets=_T2, events=events)


def _legacy_hits():
    # actual legacy TP hit payload: float trigger price + mode only
    return [_ev("TP1_HIT", 5, {"mode": "AUTO", "price": 110.0}), _ev("TP2_HIT", 7, {"mode": "AUTO", "price": 120.0})]


FINAL = lambda: _ev("FINAL_CLOSE", 9, {"reason": "AUTO_FINAL", "mode": "AUTO"})


def test_legacy_recommendation_audited_current_terms_before_the_hits_is_still_withheld():
    # owner 155832521: the legacy hit carries no revision/share and is written in its own transaction,
    # so a preceding audit row is chronology, not binding: label withheld, value and reason kept
    out = _dashboard(_legacy([_audit(1, _TERMS2)] + _legacy_hits() + [FINAL()]))
    assert "كل الأهداف" not in out and "💚 +10.00%" in out


def test_legacy_recommendation_without_audit_revision_never_claims():
    out = _dashboard(_legacy(_legacy_hits() + [FINAL()]))
    assert "كل الأهداف" not in out and "💚 +10.00%" in out


def test_legacy_audit_revision_after_the_hit_or_with_other_shares_never_claims():
    late = _dashboard(_legacy([_audit(6, _TERMS2)] + _legacy_hits() + [FINAL()]))  # revision at 6: TP1 hit (5) predates it
    assert "كل الأهداف" not in late
    shares = [{"price": "110", "close_percent": "30"}, {"price": "120", "close_percent": "70"}]
    assert "كل الأهداف" not in _dashboard(_legacy([_audit(1, shares)] + _legacy_hits() + [FINAL()]))


def test_legacy_actual_terms_edit_payloads_old_hits_never_prove_the_new_terms():
    # TP_UPDATED marker {mode: MANUAL} carries no terms; AMENDED carries them. Hits recorded under the
    # old revision (before the amendment) never count; the producer dedups TP hits so none is re-recorded.
    new_terms = [{"price": "125", "close_percent": "50"}, {"price": "130", "close_percent": "50"}]
    rec = _closed_rec(targets=SimpleNamespace(values=[{"price": "125", "close_percent": 50},
                                                      {"price": "130", "close_percent": 50}]),
                      events=[_audit(1, _TERMS2), _ev("TP1_HIT", 5, {"mode": "AUTO", "price": 110.0}),
                              _ev("TP_UPDATED", 6, {"mode": "MANUAL"}),
                              _audit(6, new_terms, "RECOMMENDATION_AUDIT_AMENDED"),
                              _ev("TP2_HIT", 7, {"mode": "AUTO", "price": 130.0}), FINAL()])
    assert "كل الأهداف" not in _dashboard(rec)


def test_legacy_audited_hit_after_first_terminal_or_two_terminals_never_claims():
    after = _legacy([_audit(1, _TERMS2), _legacy_hits()[0], FINAL(), _ev("TP2_HIT", 12, {"mode": "AUTO", "price": 120.0})])
    assert "كل الأهداف" not in _dashboard(after)
    two = _legacy([_audit(1, _TERMS2)] + _legacy_hits() + [FINAL(), _ev("FINAL_CLOSE", 11, {"reason": "AUTO_FINAL", "mode": "AUTO"})])
    assert "كل الأهداف" not in _dashboard(two)


_DROP = object()


@pytest.mark.asyncio
async def test_native_scalar_actual_writer_to_persisted_read_to_mapped_card(db_session, monkeypatch):
    """The REAL native writer (_stage_native_ordinary_exits) stages TP hits, a PARTIAL and the
    terminal AUTO_FINAL close on a real ORM row in one transaction; the rows are committed, reloaded
    and mapped by the actual repository mapper; the actual card shows the completion claim. Only the
    price-planner input (venue observations) is a stub, in isolation: no production, no network."""
    from types import SimpleNamespace as NS
    from unittest.mock import MagicMock
    from capitalguard.application.services.lifecycle_service import LifecycleService
    from capitalguard.infrastructure.db.models import Recommendation, RecommendationEvent
    from capitalguard.infrastructure.db.models.recommendation import RecommendationStatusEnum
    from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository

    service = LifecycleService(repo=RecommendationRepository(), notifier=MagicMock())
    service.outbox_service = None
    service.alert_service = None
    analyst = UserRepository(db_session).find_or_create(telegram_id=93210, first_name="N")
    rev = "native-rev-1"
    rec = Recommendation(analyst_id=analyst.id, asset="BTCUSDT", side="LONG", entry=D("100"), stop_loss=D("95"),
                         targets=[{"price": "110", "close_percent": 30}, {"price": "120", "close_percent": 70}],
                         status=RecommendationStatusEnum.ACTIVE, market="Spot", order_type="LIMIT",
                         native_order_kind="LIMIT", native_acceptance_revision=rev,
                         open_size_percent=D("100"), exit_strategy="MANUAL_CLOSE_ONLY",
                         profit_stop_active=False, profit_stop_mode="NONE", notes="")
    db_session.add(rec)
    db_session.flush()
    db_session.add(RecommendationEvent(recommendation_id=rec.id, event_type="ACTIVATED",
                                       event_data={"mode": "NATIVE_LIMIT", "revision": rev, "contract_price": "100"}))
    db_session.commit()

    obs = lambda seq, price: NS(sequence=seq, venue_ts_ms=seq * 1000, price=D(price))
    plan = [NS(kind="TARGET", target_index=1, written_price=D("110"), observation=obs(1, "110")),
            NS(kind="TARGET", target_index=2, written_price=D("120"), observation=obs(2, "120"))]
    planner = lambda **kw: plan if len(kw.get("points") or ()) > 1 else ()
    ok = await service._stage_native_ordinary_exits(
        db_session, rec, rev, {}, 2, "digest", ("p", "q"), obs(0, "100"), lambda point: {}, planner)
    assert ok is True
    db_session.commit()
    db_session.expire_all()
    stored = db_session.query(Recommendation).filter(Recommendation.id == rec.id).one()
    types = [e.event_type for e in sorted(stored.events, key=lambda e: e.id)]
    assert types.count("TP1_HIT") == 1 and types.count("TP2_HIT") == 1 and "FINAL_CLOSE" in types
    hit = next(e for e in stored.events if e.event_type == "TP2_HIT")
    assert hit.event_data["revision"] == rev and hit.event_data["contract_price"] == "120"  # the real payload
    for _e in stored.events:  # SQLite drops tzinfo; production timestamptz is aware
        if _e.event_timestamp.tzinfo is None:
            _e.event_timestamp = _e.event_timestamp.replace(tzinfo=timezone.utc)
    entity = RecommendationRepository._to_entity(stored)  # the actual read model
    assert "أُغلقت بتحقيق كل الأهداف" in _dashboard(entity)
    # Evidence-matrix negatives on the SAME real persisted rows (payloads altered in memory only).
    close = next(e for e in stored.events if e.event_type == "FINAL_CLOSE")
    hits = {e.event_type: e for e in stored.events if e.event_type in ("TP1_HIT", "TP2_HIT")}
    assert close.event_data["sequence"] == hits["TP2_HIT"].event_data["sequence"] and close.event_data["revision"] == rev  # real identity
    saved = {id(e): dict(e.event_data) for e in (close, *hits.values())}

    def card_with(mutations):
        for event, change in mutations:
            data = dict(saved[id(event)])
            for key, val in change.items():
                data.pop(key, None) if val is _DROP else data.__setitem__(key, val)
            event.event_data = data
        try:
            return _dashboard(RecommendationRepository._to_entity(stored))
        finally:
            for e in (close, *hits.values()):
                e.event_data = saved[id(e)]

    final_hit, first_hit = hits["TP2_HIT"], hits["TP1_HIT"]
    value_kept = {
        "terminal sequence mismatch": [(close, {"sequence": 99})],
        "terminal venue time mismatch": [(close, {"venue_ts_ms": 1})],
        "terminal contract price mismatch": [(close, {"contract_price": "119"})],
        "both venue times missing": [(close, {"venue_ts_ms": _DROP}), (final_hit, {"venue_ts_ms": _DROP})],
        "both sequences missing": [(close, {"sequence": _DROP}), (final_hit, {"sequence": _DROP})],
        "bool sequence on both": [(close, {"sequence": True}), (final_hit, {"sequence": True})],
        "earlier hit venue time missing": [(first_hit, {"venue_ts_ms": _DROP})],
        "earlier hit sequence missing": [(first_hit, {"sequence": _DROP})],
        "earlier hit after the terminal": [(first_hit, {"sequence": 50, "venue_ts_ms": 50000})],
        "earlier hit other revision": [(first_hit, {"revision": "other-rev"})],
        "earlier hit contract price off": [(first_hit, {"contract_price": "111"})],
    }
    for label, mutations in value_kept.items():
        out = card_with(mutations)
        assert "كل الأهداف" not in out, label  # completion label withheld
        assert "💚 +17.00%" in out, label  # Core's measured value untouched
    # a foreign terminal revision, or a terminal mode foreign to the row cohort, makes Core itself
    # refuse the cohort result (actual card: no measured result): no number invented, no label
    for label, mutations in {
            "foreign terminal revision": [(close, {"revision": "other-rev"})],
            "shared wrong cohort mode": [(close, {"mode": "NATIVE_BREAKOUT"}), (final_hit, {"mode": "NATIVE_BREAKOUT"}),
                                         (first_hit, {"mode": "NATIVE_BREAKOUT"})]}.items():
        out = card_with(mutations)
        assert "كل الأهداف" not in out and "لا نتيجة قابلة للقياس" in out and "17.00%" not in out, label
    # a recorded targets edit before the terminal (native scalar targets are editable without a revision change)
    entity = RecommendationRepository._to_entity(stored)
    edit = _orm_event("TP_UPDATED", 0, {"mode": "MANUAL"})
    edit.event_timestamp = min(_e.event_timestamp for _e in stored.events) - timedelta(seconds=1)  # before every hit
    entity.events = [edit, *entity.events]
    assert "كل الأهداف" not in _dashboard(entity)


def test_legacy_stale_trigger_price_hit_after_amendment_never_claims():
    # real producer race: process_tp_hit_event takes its trigger price from the caller and does not
    # re-validate it against the locked targets, so a hit built from the OLD price can be written
    # after the amendment commits. Its price differs from the current terms: no claim.
    new_terms = [{"price": "110", "close_percent": "50"}, {"price": "125", "close_percent": "50"}]
    rec = _closed_rec(targets=SimpleNamespace(values=[{"price": "110", "close_percent": 50},
                                                      {"price": "125", "close_percent": 50}]),
                      events=[_audit(1, _TERMS2), _audit(4, new_terms, "RECOMMENDATION_AUDIT_AMENDED"),
                              _ev("TP1_HIT", 5, {"mode": "AUTO", "price": 110.0}),
                              _ev("TP2_HIT", 7, {"mode": "AUTO", "price": 120.0}), FINAL()])
    assert "كل الأهداف" not in _dashboard(rec)
