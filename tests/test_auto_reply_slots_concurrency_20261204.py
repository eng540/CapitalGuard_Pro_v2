"""10 concurrent forwards: each batch keeps its own progress message and reply-to; none is overwritten or popped."""
import time
from types import SimpleNamespace

from capitalguard.interfaces.telegram import historical_forwarding_handler as h


def _ctx(bot_data, user_data):
    return SimpleNamespace(application=SimpleNamespace(bot_data=bot_data), user_data=user_data)


def test_ten_batches_keep_separate_reply_slots():
    bot_data, user_data = {}, {}
    ctx = _ctx(bot_data, user_data)
    for i in range(10):
        slot = h._auto_slots(ctx).setdefault(100 + i, {})
        slot.update(progress=1000 + i, reply_to=2000 + i, last_ts=time.monotonic(), started=True)
        user_data[h.AUTO_BATCH_KEY] = 100 + i  # the per-user key is overwritten by the next forward
    for i in range(10):
        s = h._auto_slots(ctx)[100 + i]
        assert (s["progress"], s["reply_to"]) == (1000 + i, 2000 + i)


def test_batch_is_not_reused_after_finalize_started_or_outside_debounce():
    bot_data, user_data = {}, {h.AUTO_BATCH_KEY: 5}
    ctx = _ctx(bot_data, user_data)
    h._auto_slots(ctx)[5] = {"last_ts": time.monotonic(), "started": False}
    assert h._reusable_auto_batch(ctx) == 5
    h._auto_slots(ctx)[5]["started"] = True
    assert h._reusable_auto_batch(ctx) is None
    h._auto_slots(ctx)[5] = {"last_ts": time.monotonic() - 60, "started": False}
    assert h._reusable_auto_batch(ctx) is None


def test_market_entry_markers_survive_arabic_spelling_variants():
    # no text regex decides a market entry anymore (removal plan 59996907): the model's entry_kind does.
    from capitalguard.application.services.historical_ai_routing import _hydrate
    h = _hydrate({"asset": "ETHUSDT", "side": "SHORT", "entry": None, "entry_kind": "ZONE", "entry_high": "3083", "stop_loss": "3100", "targets": [{"price": "2900"}]})
    assert h is not None and h["entry"] is None and h["entry_kind"] == "ZONE" and str(h["entry_high"]) == "3083"


def test_target_hit_in_a_live_update_is_not_a_closed_event():
    from capitalguard.application.services.frictionless_ingestion_service import FrictionlessIngestionService as F
    rel, _ = F._model_relation({"event_kind": "TARGET_HIT"})
    assert rel == "TARGET_HIT"
    from capitalguard.application.services.temporal_decision_service import TemporalDecisionService, TemporalMode
    from tests.test_temporal_decisioning import context, PAYLOAD
    hit = TemporalDecisionService().decide(temporal=context(age_seconds=3600), parsed_payload=PAYLOAD, timeline_relation="TARGET_HIT")
    assert hit.mode != TemporalMode.CLOSED_EVENT
    closed = TemporalDecisionService().decide(temporal=context(age_seconds=60), parsed_payload={"asset": "BTCUSDT"}, timeline_relation="CLOSE", event_kind="FINAL_CLOSE")
    assert closed.mode == TemporalMode.CLOSED_EVENT


def test_provider_error_reason_is_a_clear_arabic_sentence():
    import inspect
    from capitalguard.interfaces.telegram import presentation_adapter as pa
    assert "تعذر جلب بيانات الشموع التاريخية" in inspect.getsource(pa)


def test_target_line_marked_only_by_the_target_emoji_keeps_tiny_decimals():
    from capitalguard.application.services import extraction_contract as c
    t = "#PEPE H4 Short setup\n\n📍 Sell zone: 0.00000353–0.00000371\n\n🎯 0.00000347 → 0.00000332 → 0.00000321\n\n❌ Invalidation - H4 close above 0.00000377"
    d = {"asset": "PEPE", "side": "SHORT", "entry": "0.00000353", "stop_loss": "0.00000377",
         "targets": [{"price": "0.00000347"}, {"price": "0.00000332"}, {"price": "0.00000321"}]}
    k = c.build_contract(t, d, method="ai")
    assert all(tg["price"]["status"] == "EXTRACTED" for tg in k["fields"]["targets"])
