"""Correction-confirm v3: explicit receipt/scheduling ack only, weighted-entry preservation
through the existing historical simulation, synthetic channel identity only."""
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from capitalguard.interfaces.telegram import historical_forwarding_handler as hfh
from capitalguard.interfaces.telegram import text_signal_handler as tsh

ACTOR = 913
SYNTHETIC_CHANNEL = {"id": -1009999999999, "title": "Synthetic Test Channel", "message_id": 777}
PUB = datetime(2026, 12, 20, 8, 28, 1, tzinfo=timezone.utc)


class FakeJobQueue:
    """Public JobQueue interface only (run_once + jobs), like python-telegram-bot 21.4."""

    def __init__(self, scheduled):
        self._scheduled = scheduled
        self._jobs = []

    def run_once(self, callback, when=None, name=None, **kwargs):
        job = NS(name=name, data=kwargs.get("data"))
        self._jobs.append(job)
        self._scheduled.append(name)
        return job

    def jobs(self):
        return tuple(self._jobs)

    def get_jobs_by_name(self, name):
        return tuple(job for job in self._jobs if job.name == name)


def draft(**kw):
    p = tsh.forward_preview_from_reading("BTCUSDT بيع العقود الآجلة Futures", {
        "asset": "BTCUSDT", "side": "SHORT", "entry": "46568", "stop_loss": "46789.4835",
        "market": "Futures",
        "targets": [{"price": "46464.7842", "close_percent": 30},
                    {"price": "46418.2263", "close_percent": 50},
                    {"price": "46371.6684", "close_percent": 20}]},
        451, PUB, dict(SYNTHETIC_CHANNEL))
    p.update(pid=uuid.uuid4().hex[:12], review_only=True, review_actor=ACTOR, review_chat=ACTOR,
             card_message_id=901, form_actor=ACTOR, source_message_id=777)
    p.update(kw)
    return p


def press(p):
    q = NS(data=f"txtrec:cf:{p['pid']}", answer=AsyncMock(), edit_message_text=AsyncMock(),
           message=NS(chat_id=ACTOR, chat=NS(type="private"), message_id=901),
           from_user=NS(id=ACTOR))
    return NS(callback_query=q, effective_chat=NS(id=ACTOR), effective_user=NS(id=ACTOR)), q


# --- blocker 1: a refusal reply is not acceptance; draft kept, one Arabic reason, retry once ---
@pytest.mark.asyncio
async def test_refusal_reply_keeps_draft_then_retry_succeeds_once(monkeypatch):
    p = draft()
    scheduled = []
    ctx = NS(user_data={tsh.PREVIEW_KEY: p},
             bot=NS(send_message=AsyncMock(return_value=NS(message_id=5))),
             job_queue=FakeJobQueue(scheduled),
             application=NS(bot_data={}))
    calls = []

    async def refusing_then_accepting(update, context, db_session=None, db_user=None, **kwargs):
        calls.append(update.message.text)
        if len(calls) == 1:
            await update.message.reply_text(
                "⚠️ تحتاج الرسالة مراجعة:\n• سبب تجريبي\nلم تُنشأ توصية ولم تُشغّل محاكاة.")
            return
        context.job_queue.run_once(
            lambda c: None, when=0, name=f"frictionless-historical:{ACTOR}:7",
            data={"batch_id": 7, "chat_id": ACTOR,
                  "correction_request_id": kwargs.get("correction_request_id")})
        await update.message.reply_text("📥 جارٍ استخراج القيم وتجهيز النتيجة…")

    monkeypatch.setattr(hfh, "direct_historical_forward_handler", refusing_then_accepting)
    monkeypatch.setattr(hfh, "record_forward_edit", lambda *a, **k: True)

    update, q = press(p)
    await tsh._handoff_to_historical(update, ctx, object(), NS(id=1), p)
    assert tsh.get_preview(ctx) is p and p["entry"] == "46568"  # draft kept, latest values
    assert not tsh.preview_edit_in_progress(p["pid"])  # claim released for retry
    edits = [c.args[0] for c in q.edit_message_text.await_args_list if c.args]
    assert not any("بدأت المحاكاة" in e for e in edits)  # never shown as started
    sent = [c.kwargs.get("text", "") for c in ctx.bot.send_message.await_args_list]
    assert len(sent) == 1 and "تحتاج الرسالة مراجعة" in sent[0] and "المسودة باقية" in sent[0]

    update, q = press(p)
    await tsh._handoff_to_historical(update, ctx, object(), NS(id=1), p)
    assert tsh.get_preview(ctx) is None and len(calls) == 2
    assert scheduled == [f"frictionless-historical:{ACTOR}:7"]
    edits = [c.args[0] for c in q.edit_message_text.await_args_list if c.args]
    assert any("بدأت المحاكاة" in e for e in edits)  # only after explicit receipt/scheduling


@pytest.mark.asyncio
async def test_scheduling_alone_is_explicit_ack_and_silence_is_not(monkeypatch):
    p = draft()
    bot = NS(send_message=AsyncMock(return_value=NS(message_id=5)))
    scheduled = []
    ctx = NS(bot=bot, user_data={}, application=NS(bot_data={}),
             job_queue=FakeJobQueue(scheduled))
    monkeypatch.setattr(hfh, "record_forward_edit", lambda *a, **k: True)

    async def silent(update, context, db_session=None, db_user=None, **kwargs):
        return None

    monkeypatch.setattr(hfh, "direct_historical_forward_handler", silent)
    with pytest.raises(tsh.HandoffNotAcknowledged, match="المسودة باقية"):
        await tsh.run_historical_handoff(bot, ACTOR, NS(id=ACTOR), object(), NS(id=1), p,
                                         context=ctx)
    assert not tsh.preview_edit_in_progress(p["pid"])

    async def scheduling_only(update, context, db_session=None, db_user=None, **kwargs):
        # Scheduling alone (observed via public jobs()) is explicit acknowledgement when
        # the job carries this correction request's own identity.
        context.job_queue.run_once(
            lambda c: None, when=0, name=f"frictionless-historical:{ACTOR}:9",
            data={"batch_id": 9, "chat_id": ACTOR,
                  "correction_request_id": kwargs.get("correction_request_id")})

    monkeypatch.setattr(hfh, "direct_historical_forward_handler", scheduling_only)
    ack = await tsh.run_historical_handoff(bot, ACTOR, NS(id=ACTOR), object(), NS(id=1), p,
                                           context=ctx)
    assert ack["accepted"] is True and ack["scheduled"] == [f"frictionless-historical:{ACTOR}:9"]


# --- blocker 2: weighted 60/40 preserved through reading -> projection -> materialization ->
#     existing replay engine -> measured result (not merely two prices sent) ---
WEIGHTED_TEXT = "\n".join([
    "BTCUSDT SHORT", "Market: Futures", "Entry: 46568 (60%)", "Entry 2: 46650 (40%)",
    "SL: 46789.4835", "TP1: 46464.7842 (30%)", "TP2: 46418.2263 (50%)",
    "TP3: 46371.6684 (20%)",
])
READING = {
    "asset": "BTCUSDT", "side": "SHORT", "entry": "46568", "stop_loss": "46789.4835",
    "market": "FUTURES", "entry_kind": "LADDER",
    "entry_levels": [{"price": "46568", "weight_pct": "60"}, {"price": "46650", "weight_pct": "40"}],
    "targets": [{"price": "46464.7842", "close_percent": 30, "pct_observed": True},
                {"price": "46418.2263", "close_percent": 50, "pct_observed": True},
                {"price": "46371.6684", "close_percent": 20, "pct_observed": True}],
}


def test_weighted_entry_resolved_not_multi_entry_blocked():
    from capitalguard.application.services.historical_structured_review import source_review
    review = source_review({"final_reading": READING}, WEIGHTED_TEXT)
    assert review["issues"] == []
    assert review["entry_levels"] == [{"price": "46568", "weight_pct": "60"},
                                      {"price": "46650", "weight_pct": "40"}]
    # Levels carried without weights: path levels stay, return unresolved;
    # a second level absent from the reading hard-holds (raw never fills it).
    unweighted = WEIGHTED_TEXT.replace(" (60%)", "").replace(" (40%)", "")
    bare = {**READING, "entry_levels": [{"price": "46568"}, {"price": "46650"}]}
    review = source_review({"final_reading": bare}, unweighted)
    assert ("ENTRY_WEIGHTS_UNRESOLVED", "entry") in review["issues"] and review["entry_levels"] == []
    absent = {k: v for k, v in READING.items() if k != "entry_levels"}
    review = source_review({"final_reading": absent}, WEIGHTED_TEXT)
    assert ("MULTI_ENTRY", "entry") in review["issues"] and review["entry_levels_all"] == []


def test_weighted_entry_reaches_measured_result(db_session):
    from capitalguard.application.services.historical_ai_first_adapter import authoritative_record
    from capitalguard.application.services.historical_ai_routing_record import raw_text_sha256
    from capitalguard.application.services.historical_market_replay_service import (
        HistoricalMarketReplayService, MarketCandle)
    from capitalguard.application.services.historical_signal_materialization_service import (
        HistoricalSignalMaterializationService)
    from capitalguard.application.services.historical_signal_service import HistoricalSignalService
    from capitalguard.application.services.historical_single_truth import projection_from_record
    from capitalguard.application.services.replay_measurement import Levels, measure
    from capitalguard.infrastructure.db.models import (
        HistoricalCanonicalMessage, HistoricalForwardReceipt, HistoricalImportBatch,
        HistoricalMessageRevision, HistoricalRecommendationDraft, HistoricalSignalMaterialization)
    from capitalguard.infrastructure.db.repository import UserRepository
    from sqlalchemy import select

    record = {"mode": "AI_FIRST", "raw_text_sha256": raw_text_sha256(WEIGHTED_TEXT),
              "final_reading": READING}
    authoritative = authoritative_record(record, WEIGHTED_TEXT)
    assert authoritative["needs_review"] is False
    assert authoritative["reading"]["entry_levels"] == [
        {"price": "46568", "weight_pct": "60"}, {"price": "46650", "weight_pct": "40"}]
    projection = projection_from_record(authoritative, {}, None)
    assert projection["status"] == "SUCCESS"
    assert projection["canonical"]["entry_levels"] == authoritative["reading"]["entry_levels"]

    owner = UserRepository(db_session).find_or_create(telegram_id=ACTOR, first_name="T")
    batch = HistoricalImportBatch(batch_ref="HB-V3-WEIGHTED", source_kind="FORWARD",
                                  requested_by_user_id=owner.id, status="STAGING",
                                  manifest_hash="manifest-v3-weighted")
    db_session.add(batch)
    db_session.flush()
    evidence = HistoricalSignalService().ingest_evidence(
        db_session, source_kind="AUTHORIZED_USER_HISTORY", message_timestamp=PUB,
        raw_text=WEIGHTED_TEXT)
    receipt = HistoricalForwardReceipt(
        batch_id=batch.id, evidence_id=evidence.id, forwarding_user_id=owner.id,
        receiver_chat_id=ACTOR, receiver_message_id=901,
        source_chat_id=SYNTHETIC_CHANNEL["id"], source_message_id=777,
        source_origin_type="CHANNEL", source_message_timestamp=PUB,
        raw_text=WEIGHTED_TEXT, content_hash="c" * 64, validation_status="STAGED",
        metadata_json={"intake_mode": "DIRECT_AUTO", "ai_routing": record})
    message = HistoricalCanonicalMessage(
        source_kind="TELEGRAM_CHANNEL", source_chat_id=SYNTHETIC_CHANNEL["id"],
        external_message_id=777, first_observed_at=PUB)
    db_session.add_all([receipt, message])
    db_session.flush()
    revision = HistoricalMessageRevision(
        message_id=message.id, revision_number=1, observed_at=PUB, source_timestamp=PUB,
        content_hash="d" * 64, raw_text=WEIGHTED_TEXT, source_origin_type="CHANNEL",
        receipt_id=receipt.id, evidence_id=evidence.id)
    db_session.add(revision)
    db_session.flush()
    draft_row = HistoricalRecommendationDraft(
        revision_id=revision.id, draft_kind="NEW_RECOMMENDATION",
        confidence_score=Decimal("0.9000"), status="ACCEPTED", evidence_chain_json={})
    db_session.add(draft_row)
    db_session.flush()

    signal = HistoricalSignalMaterializationService().materialize(db_session, draft_id=draft_row.id)
    bridge = db_session.execute(select(HistoricalSignalMaterialization)).scalar_one()
    assert bridge.provenance_json["entry_levels"] == authoritative["reading"]["entry_levels"]
    assert Decimal(str(signal.entry)) == Decimal("46568")

    def candle(minute, o, h, low, c):
        return MarketCandle(asset="BTCUSDT", market="FUTURES",
                            open_time=PUB + timedelta(minutes=minute),
                            open=Decimal(o), high=Decimal(h), low=Decimal(low),
                            close=Decimal(c), volume=Decimal("1"), data_source="TEST")

    candles = [
        candle(0, "46500", "46600", "46490", "46568"),   # leg 1 fills
        candle(1, "46590", "46660", "46580", "46640"),   # leg 2 fills (60/40 funded)
        candle(2, "46500", "46510", "46360", "46380"),   # all targets
        candle(3, "46380", "46400", "46370", "46390"),
    ]
    events = HistoricalMarketReplayService().replay_candles(
        db_session, signal_id=signal.id, candles=candles,
        replay_end=PUB + timedelta(minutes=10), fetched_at=PUB + timedelta(hours=1))
    assert [e.event_type for e in events] == ["ACTIVATED", "ENTRY2", "TP1", "TP2", "TP3"]

    result = measure(
        Levels("SHORT", Decimal("46568"), Decimal("46789.4835"),
               (Decimal("46464.7842"), Decimal("46418.2263"), Decimal("46371.6684")),
               (Decimal("0.30"), Decimal("0.50"), Decimal("0.20"))),
        events, candles, window_start=PUB)
    assert result["status"] == "CLOSED_TARGETS"
    assert result["funded_pct"] == "100.00" and result["realized_pct"] == "100.00"
    assert [leg["filled"] for leg in result["entry_levels"]] == [True, True]
    assert Decimal(result["pnl_pct"]) > 0 and Decimal(result["r_multiple"]) > 0


def test_weighted_entry_unfilled_leg_stays_residual():
    from capitalguard.application.services.replay_measurement import Levels, measure
    levels = Levels("SHORT", Decimal("46568"), Decimal("46789.4835"),
                    (Decimal("46464.7842"),), (Decimal("1"),),
                    entry_levels=((Decimal("46568"), Decimal("0.6")),
                                  (Decimal("46650"), Decimal("0.4"))))
    events = [
        {"type": "ACTIVATED", "timestamp": PUB, "price": "46568"},
        {"type": "TP1", "timestamp": PUB + timedelta(minutes=5), "price": "46464.7842"},
    ]
    result = measure(levels, events, [], window_start=PUB)
    assert result["funded_pct"] == "60.00"
    assert result["realized_pct"] == "60.00" and result["residual_pct"] == "40.00"
    assert [leg["filled"] for leg in result["entry_levels"]] == [True, False]
