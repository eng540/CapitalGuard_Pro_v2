"""Reviewer 2026-12-29 10:37 Aden, items 5+20+18 (partial).

- /open counters disagreed: text counted all personal UserTrades
  (including plan rows no list renders), buttons counted the item list
  including analyst-own recommendations no text line named, the private
  lists added plan-monitor links the hub did not count, and a 30s hub
  cache sat beside fresh lists.
- «حدث مسجّل» with no description: CREATED_PENDING (every pending/zone
  plan's first event) and several other written types had no label.
- Zone-plan events showed «وضع غير متاح» at one shared time with no
  event-vs-save separation: mode NATIVE_PLAN had no label, the stored
  plan_venue_clock was read by no surface, and event_timestamp (the
  save instant, shared by a whole staged transaction) posed as the
  event time.  The plan TARGET event also carried no detail at all.
"""
import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace as NS

from capitalguard.application.display_presentation import (
    arabic_event_label, arabic_mode_label, event_label_ar, is_plan_event,
    mode_label_ar, plan_event_clock,
)
from capitalguard.application.services.audit_service import _add_event_clocks
from capitalguard.application.services.recommendation_record import _event_view
from capitalguard.application.services.trade_service import TradeService
from capitalguard.interfaces.telegram.ui_texts import PortfolioViews, _build_clean_timeline

RECORDED = datetime(2026, 12, 29, 7, 32, 5, tzinfo=timezone.utc)
VENUE = "2026-12-29T07:31:58+00:00"


def _item(source, status):
    return NS(source_type=source, unified_status=status)


def test_open_counters_one_partition_sums_to_totals():
    items = (
        [_item("DIRECT_INPUT", "ACTIVE")] * 1
        + [_item("DIRECT_INPUT", "WATCHLIST")] * 2
        + [_item("TRACKED_RECOMMENDATION", "ACTIVE")] * 3
        + [_item("TRACKED_RECOMMENDATION", "WATCHLIST")] * 1  # incl. plan monitor
        + [_item("ANALYST_RECOMMENDATION", "ACTIVE")] * 1  # the live zone plan
        + [_item("ANALYST_RECOMMENDATION", "WATCHLIST")] * 3
    )
    counts = TradeService.count_open_positions(items)
    assert counts["active"] == 5 and counts["watchlist"] == 6
    assert counts["active"] == (counts["direct_active"] + counts["tracked_active"]
                                + counts["analyst_active"])
    assert counts["watchlist"] == (counts["direct_watchlist"] + counts["tracked_watchlist"]
                                   + counts["analyst_watchlist"])


def test_hub_text_names_every_partition_and_matches_buttons():
    sent = []

    class Msg:
        async def reply_text(self, text, **kw):
            sent.append((text, kw))

    asyncio.run(PortfolioViews.render_hub(
        NS(callback_query=None, effective_message=Msg()), "مالك", {}, 5, 6, True,
        direct_active_count=1, direct_watchlist_count=2,
        tracked_active_count=3, tracked_watchlist_count=1,
        analyst_active_count=1, analyst_watchlist_count=3,
        plan_personal_count=2))
    text, kw = sent[0]
    assert "صفقاتي المباشرة: 2 بانتظار التفعيل، 1 مفعّلة" in text
    assert "توصيات متابَعة: 3 مفعّلة، 1 قيد المتابعة" in text
    assert "توصياتي كمحلل: 1 مفعّلة، 3 بانتظار التفعيل" in text
    assert "خطط منطقة شخصية خارج هذه القوائم: 2" in text
    labels = [b.text for row in kw["reply_markup"].inline_keyboard for b in row]
    assert any("كل العناصر المفعّلة (5)" in x for x in labels)
    assert any("كل عناصر المتابعة (6)" in x for x in labels)
    assert any("سجل صفقاتي (3)" in x for x in labels)
    assert any("التوصيات المتابَعة (4)" in x for x in labels)


def test_every_written_event_type_and_native_mode_is_named():
    for kind in ("CREATED_PENDING", "CREATED_ACTIVE", "FORWARDED",
                 "PENDING_REMINDER_SENT", "WATCH_STOP_TOUCHED",
                 "WATCH_TARGET_REACHED", "WATCH_EXPIRED", "WATCH_CANCELLED",
                 "WATCH_REPLAY_PARTIAL", "RETRO_CANCELLED", "TARGETS_UPDATED",
                 "ENTRY_UPDATED", "MANUAL_CORRECTION", "ENTRY_LEG_FILLED",
                 "PLAN_EVIDENCE_HELD", "WATCH_TP2_HIT"):
        assert event_label_ar(kind) != "حدث مسجّل", kind
    assert arabic_event_label("CREATED_PENDING") == "أُنشئت بانتظار التفعيل"
    for mode in ("NATIVE_PLAN", "NATIVE_LIMIT", "NATIVE_BREAKOUT",
                 "HISTORICAL_REPLAY", "AUTO", "MANUAL",
                 "EXPLICIT_CONTINUUM"):
        assert mode_label_ar(mode), mode
        assert arabic_mode_label(mode) != "وضع غير متاح", mode
    assert arabic_mode_label("NATIVE_PLAN") == "خطة منطقة مرتبة"
    assert arabic_mode_label("EXPLICIT_CONTINUUM") == "تفعيل صريح عند بلوغ الدخول"
    # A genuinely unknown future type/mode stays generic, never raw.
    assert event_label_ar("SOME_FUTURE_EVENT") == "حدث مسجّل"
    assert arabic_mode_label("SOME_FUTURE_MODE") == "وضع غير متاح"


def test_plan_event_clock_validation():
    clock = plan_event_clock({"plan_venue_clock": {"basis": "VENUE_POINT", "utc": VENUE}})
    assert clock == {"utc": VENUE, "basis": "VENUE_POINT",
                     "basis_ar": "نقطة تداول في المنصة"}
    assert plan_event_clock({"plan_venue_clock": {"basis": "FINAL_CANDLE_END",
                                                  "utc": VENUE}})["basis_ar"] == "نهاية الشمعة الختامية"
    assert plan_event_clock({"plan_venue_clock": {"basis": "GUESSED", "utc": VENUE}}) is None
    assert plan_event_clock({"plan_venue_clock": {"basis": "VENUE_POINT",
                                                  "utc": "2026-12-29T10:31:58+03:00"}}) is None
    assert plan_event_clock({}) is None and plan_event_clock(None) is None
    assert is_plan_event({"mode": "NATIVE_PLAN"})
    assert not is_plan_event({"mode": "AUTO"})


def _plan_event(data):
    return NS(event_type="FINAL_CLOSE", event_timestamp=RECORDED, event_data=data)


def test_audit_clocks_separate_event_from_save():
    item = {}
    _add_event_clocks(item, _plan_event(
        {"mode": "NATIVE_PLAN",
         "plan_venue_clock": {"basis": "VENUE_POINT", "utc": VENUE}}))
    assert item["event_at_utc"] == VENUE
    assert item["recorded_at_utc"] == RECORDED.isoformat()
    assert item["event_time_basis_ar"] == "نقطة تداول في المنصة"

    item = {}
    _add_event_clocks(item, _plan_event({"mode": "NATIVE_PLAN", "plan_effect": {}}))
    assert item["event_at_utc"] is None
    assert item["event_time_basis"] == "UNPROVEN"
    assert item["recorded_at_utc"] == RECORDED.isoformat()

    item = {}
    _add_event_clocks(item, NS(event_type="CREATED_PENDING",
                               event_timestamp=RECORDED, event_data={}))
    assert "event_at_utc" not in item
    assert item["recorded_at_utc"] == RECORDED.isoformat()


def test_record_event_view_names_mode_and_both_times():
    view = _event_view(_plan_event(
        {"mode": "NATIVE_PLAN", "price": "1568",
         "plan_venue_clock": {"basis": "VENUE_POINT", "utc": VENUE}}))
    assert view["label_ar"] == "إغلاق التوصية"
    assert view["mode_label_ar"] == "خطة منطقة مرتبة"
    assert view["event_at"] == VENUE
    assert view["recorded_at"] == RECORDED.isoformat()
    assert view["at"] == RECORDED.isoformat()  # compatibility: save time


def test_clean_timeline_separates_plan_event_and_save_time():
    event = NS(event_type="FINAL_CLOSE", event_timestamp=RECORDED,
               event_data={"mode": "NATIVE_PLAN",
                           "plan_venue_clock": {"basis": "VENUE_POINT", "utc": VENUE}})
    text = _build_clean_timeline(NS(events=[event]))
    assert "إغلاق التوصية" in text
    assert "خطة منطقة مرتبة" in text
    assert "وقت الحدث" in text and VENUE in text
    assert "وقت الحفظ" in text
    assert "وضع غير متاح" not in text


def test_plan_target_writer_carries_clock_only_not_plan_effect():
    import inspect

    from capitalguard.application.services import lifecycle_service

    # The staged-prefix loop is the only ordered-plan TARGET writer; read
    # the module source for its exact call shape.  The TP<n>_HIT row is a
    # derived marker of the partial/close transition: it carries the venue
    # clock (so /events names its own event time) but never plan_effect,
    # which belongs to the PARTIAL/FINAL_CLOSE row alone —
    # _read_ordered_plan_events reconstructs prior effects from
    # plan_effect rows and explicitly skips TP hits, so a duplicated
    # plan_effect would double-count the target effect (and did: it is
    # what failed CI #8378's PostgreSQL job, whose reply-binding test
    # filters events by plan_effect).
    source = inspect.getsource(lifecycle_service)
    assert "evidence=({'plan_venue_clock': detail['plan_venue_clock']}" in source
    # No target writer anywhere passes the full detail (the partial/close
    # writers legitimately do; the derived TP marker must not).
    import re

    assert not re.search(r"_stage_recommendation_target\([^)]*evidence=detail", source)

    # Behavioural pin: staging a target with clock-only evidence records
    # the clock and no plan_effect.
    added = []
    session = NS(add=added.append)
    lifecycle_service.LifecycleService._stage_recommendation_target(
        session, NS(id=7), 1, 110, "NATIVE_PLAN",
        evidence={"plan_venue_clock": {"basis": "VENUE_POINT", "utc": VENUE}})
    (event,) = added
    assert event.event_type == "TP1_HIT"
    assert event.event_data["plan_venue_clock"] == {"basis": "VENUE_POINT", "utc": VENUE}
    assert "plan_effect" not in event.event_data
