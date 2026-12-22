import asyncio
import inspect
from decimal import Decimal

from capitalguard.application.services import historical_single_truth as H
from capitalguard.application.services import single_truth_extraction as S
from capitalguard.application.services.historical_ai_routing import AI_PARSED, NON_SIGNAL, PROVIDER_FAILURE

JUP = ("#JUP Spot Setup  Entry 1 - 0.2350 (30%) Limit Entry  Entry 2 - 0.2170 (30%)  Entry 3 - 0.2010 (40%)  "
       "Targets - 0.2585 - 0.2820 - 0.3080  Stoploss - 0.1890")


def jup(**o):
    r = {"message_kind": "SIGNAL", "asset": {"value": "JUP", "evidence": "#JUP"}, "entry_kind": "LADDER",
         "side": {"value": "LONG", "source": "INFERRED_FROM_PRICES", "evidence": ""},
         "entries": [{"price": "0.2350", "pct": 30, "evidence": "Entry 1 - 0.2350 (30%)"}, {"price": "0.2170", "pct": 30, "evidence": "Entry 2 - 0.2170 (30%)"},
                     {"price": "0.2010", "pct": 40, "evidence": "Entry 3 - 0.2010 (40%)"}],
         "stop_loss": {"value": "0.1890", "evidence": "Stoploss - 0.1890"},
         "targets": [{"price": "0.2585", "evidence": "0.2585"}, {"price": "0.2820", "evidence": "0.2820"}, {"price": "0.3080", "evidence": "0.3080"}],
         "market": {"value": "SPOT", "evidence": "Spot Setup"}}
    r.update(o)
    return r


def route(replies, text=JUP, **kw):
    it = iter(replies)

    async def call(t, fb):
        r = next(it)
        if isinstance(r, Exception):
            raise r
        return r
    return asyncio.run(H.route_text_single_truth(text, call, **kw))


def test_jup_inferred_side_is_shown_but_forced_to_review_and_never_activatable():
    d, rec = route([jup()])
    assert d.outcome == AI_PARSED and d.stage and d.parse_status == "PARTIAL" and d.parser_path == "single_truth"
    assert d.data["entry"] == Decimal("0.2350") and d.data["stop_loss"] == Decimal("0.1890") and d.data["side"] == "LONG"
    assert d.data["side_source"] == "INFERRED_FROM_PRICES" and d.data["market"] == "SPOT"
    assert "المحاكاة تستخدم المستوى الأول" in d.data["entry_note"]
    assert rec["needs_review"] is True and any(r["code"] == "SIDE_INFERRED" and r["field"] == "side" for r in rec["reasons"])
    assert any("مستنتج" in line for line in H.review_reasons_ar(rec))
    assert S.Reading(kind="SIGNAL", side="LONG", side_source=S.SIDE_INFERRED).activatable_side is False
    assert S.Reading(kind="SIGNAL", side="LONG", side_source=S.SIDE_STATED).activatable_side is True


def test_update_or_result_with_values_never_stages_as_a_new_signal():
    upd = {"message_kind": "UPDATE", "asset": {"value": "JUP", "evidence": "#JUP"},
           "side": {"value": None, "source": "NONE", "evidence": ""},
           "entries": [{"price": "0.2350", "evidence": "0.2350"}], "stop_loss": {"value": None, "evidence": ""},
           "targets": [], "market": {"value": None, "evidence": ""}}
    d, rec = route([upd] * 3, text="#JUP moved to 0.2350")
    # Plan 3.4 v2: a non-signal kind beside plan fields is a named conflict
    # kept in the denominator, still never staged as a new signal.
    assert d.outcome == NON_SIGNAL and d.stage is False and d.failure_class == "MESSAGE_KIND_PLAN_CONFLICT"
    assert "message_kind_plan_conflict" in rec["partial_reasons"]
    res = dict(upd, message_kind="RESULT")
    d, rec = route([res] * 3, text="#JUP closed at 0.2350")
    assert d.outcome == NON_SIGNAL and d.stage is False
    assert "message_kind_plan_conflict" in rec["partial_reasons"]


def test_suspect_not_signal_goes_to_review_with_the_reason_and_no_none_card():
    from capitalguard.interfaces.telegram.presentation_adapter import build_single_result_card
    suspect = {"message_kind": "NOT_SIGNAL"}
    d, rec = route([suspect] * 3, text="#JUP entry 0.2350 stop 0.1890 targets 0.2585 0.2820")
    assert d.outcome == NON_SIGNAL and d.stage is False and d.parse_status == "PARTIAL" and d.failure_class == "SINGLE_TRUTH_REVIEW"
    assert rec["needs_review"] is True and any(r["code"] == "NOT_SIGNAL_SUSPECT" for r in rec["reasons"])
    lines = H.review_reasons_ar(rec)
    assert any("غير توصية" in line for line in lines)
    card = build_single_result_card(dict(d.data), temporal_route="LIVE", source_timestamp=None, source_title="x",
                                    internal_status="PARTIAL", needs_review=True, review_reasons=tuple(lines))
    assert "None" not in card.text and "تحتاج مراجعة" in card.text


def test_ordinal_entry_is_reasked_and_never_staged_as_entry_1():
    bad = jup(entries=[{"price": "1", "pct": 30, "evidence": "Entry 1 - 0.2350 (30%)"}] + jup()["entries"][1:])
    d, rec = route([bad, jup()])
    assert d.data["entry"] == Decimal("0.2350") and rec["attempts"] == 2
    d, rec = route([bad] * 3)
    assert d.parse_status == "PARTIAL" and rec["needs_review"] is True and any(r["code"] == "VALUE_NOT_IN_EVIDENCE" for r in rec["reasons"])


def test_a_short_the_text_never_states_is_review_with_a_specific_reason():
    bad = jup(side={"value": "SHORT", "source": "STATED", "evidence": "Spot Setup"})
    d, rec = route([bad] * 3)
    lines = H.review_reasons_ar(rec)
    assert d.parse_status == "PARTIAL" and any("الاتجاه" in l for l in lines) and any("ترتيب الدخول" in l for l in lines)


def test_provider_failure_is_pending_not_parser_values():
    d, rec = route([S.AiProviderError("x")] * 3, provider_backoff=(0,))
    assert d.outcome == PROVIDER_FAILURE and not d.stage and d.data == {} and d.failure_class == "SINGLE_TRUTH_PENDING"
    d, rec = route([jup(entries=[]), S.AiProviderError("x")] + [S.AiProviderError("x")] * 2, provider_backoff=(0,))
    # Plan 3.4 v2: a failed re-read never erases the partial already saved.
    assert d.outcome == AI_PARSED and d.stage is False and rec["needs_review"] is True


def test_reader_disabled_is_a_visible_state_not_a_silent_pending():
    d, rec = route([S.AiProviderError("reader_disabled")] * 3, provider_backoff=(0,))
    assert d.outcome == PROVIDER_FAILURE and not d.stage and d.failure_class == "SINGLE_TRUTH_READER_DISABLED"
    from capitalguard.interfaces.telegram import historical_ai_retry as R
    assert "SINGLE_TRUTH_READER_DISABLED" not in R.TRANSIENT_CLASSES and "SINGLE_TRUTH_PENDING" in R.TRANSIENT_CLASSES


def test_not_signal_and_unreadable_replies():
    d, _ = route([{"message_kind": "NOT_SIGNAL"}], text="good morning all")
    assert d.outcome == NON_SIGNAL and not d.stage
    d, _ = route([{"message_kind": "?"}] * 3)
    assert d.outcome == PROVIDER_FAILURE and d.failure_class == "SINGLE_TRUTH_UNREADABLE"


def test_zone_note_and_first_written_price_is_the_entry():
    txt = "#SOL Spot Buy Setup  Entry Zone: 76.2 - 66.2  Targets : 81 - 87  Invalidation: 63.67"
    r = {"message_kind": "SIGNAL", "asset": {"value": "SOL", "evidence": "#SOL"}, "entry_kind": "ZONE", "side": {"value": "LONG", "source": "STATED", "evidence": "Buy"},
         "entries": [{"price": "76.2", "price_to": "66.2", "evidence": "Entry Zone: 76.2 - 66.2"}], "stop_loss": {"value": "63.67", "evidence": "Invalidation: 63.67"},
         "targets": [{"price": "81", "evidence": "81"}, {"price": "87", "evidence": "87"}], "market": {"value": "SPOT", "evidence": "Spot"}}
    d, _ = route([r], text=txt)
    assert d.data["entry"] == Decimal("76.2") and "نطاق دخول" in d.data["entry_note"] and "66.2" in d.data["entry_note"]


def test_a_needs_review_record_cannot_reach_replay_recommendation_or_action_buttons():
    d, rec = route([jup()])
    assert rec["needs_review"] is True
    projection = H.projection_from_record(rec, {}, "FUTURES")
    assert projection["status"] != "SUCCESS"  # the auto-progress gate requires exactly SUCCESS
    gate_blocked = projection.get("status") != "SUCCESS"
    assert gate_blocked is True
    from capitalguard.interfaces.telegram.presentation_adapter import build_single_result_card
    card = build_single_result_card(dict(d.data, semantic_status=projection["status"]), temporal_route="LIVE", source_timestamp=None,
                                    source_title="x", internal_status="PARTIAL", allowed_actions=("DISMISS",),
                                    callback_data_factory=lambda a: f"cb:{a}", needs_review=True,
                                    review_reasons=tuple(H.review_reasons_ar(rec)))
    labels = [b.text for row in (card.reply_markup.inline_keyboard if card.reply_markup else []) for b in row]
    assert labels == ["إلغاء"]  # review cards get DISMISS only: no import, accept, track or retry action


def test_flag_is_exact_and_the_module_uses_no_parser():
    import os
    old = os.environ.get("HISTORICAL_AI_ROUTING_MODE")
    try:
        for v, exp in (("SINGLE_TRUTH", True), ("AI_FIRST", False), ("", False), ("single_truth", False)):
            os.environ["HISTORICAL_AI_ROUTING_MODE"] = v
            assert H.single_truth_live() is exp
    finally:
        if old is None:
            os.environ.pop("HISTORICAL_AI_ROUTING_MODE", None)
        else:
            os.environ["HISTORICAL_AI_ROUTING_MODE"] = old
    src = inspect.getsource(H)
    assert "historical_parser_service" not in src and "local.data" not in src


def test_card_shows_specific_reasons_and_the_entry_note():
    from capitalguard.interfaces.telegram.presentation_adapter import build_single_result_card
    d, rec = route([jup(side={"value": "SHORT", "source": "STATED", "evidence": "Spot Setup"})] * 3)
    card = build_single_result_card(dict(d.data, semantic_status="COMPLETE"), temporal_route="LIVE", source_timestamp=None, source_title="x", internal_status="PARSED",
                                    needs_review=True, review_reasons=tuple(H.review_reasons_ar(rec)), entry_note=d.data["entry_note"])
    assert "• " in card.text and "الاتجاه" in card.text and "المحاكاة تستخدم المستوى الأول" in card.text
    assert "لم تُطابَق بعض القيم" not in card.text
    plain = build_single_result_card(dict(d.data), temporal_route="LIVE", source_timestamp=None, source_title="x", internal_status="PARSED", needs_review=True)
    assert "القيم قُرئت آلياً من الرسالة ولم تُراجَع بعد" in plain.text


def test_cards_never_promise_a_web_edit_button_that_does_not_exist():
    from capitalguard.interfaces.telegram import presentation_adapter as pa
    import inspect
    src = inspect.getsource(pa)
    assert "من زر التعديل في Web" not in src and "بسرعة من Web" not in src
    assert "لا يوجد زر تعديل بعد" in src
