"""Correction-confirm v5: the acknowledgement is bound to the correction request itself.

Reviewer blocker on v4: confirmation counted a result job belonging to ANOTHER request
in the same chat as this draft's receipt. When a refusal coincided with scheduling a
result for another request, the draft was deleted and «بدأت المحاكاة» was shown with no
acknowledgement belonging to it, while the refusal alone kept it.

Fix: each confirm attempt mints a correction_request_id, the handler carries it into the
result job's data (job name stays chat:batch, one debounced finalize) and echoes it in
the duplicate acknowledgement; only a matching job/acknowledgement (or this request's
own proxy receipt reply) acknowledges the draft.

Synthetic identities only. Isolated tests are not acceptance.
"""
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from telegram.ext import JobQueue

from capitalguard.interfaces.telegram import historical_forwarding_handler as hfh
from capitalguard.interfaces.telegram import text_signal_handler as tsh

ACTOR = 913
PUB = datetime(2026, 12, 20, 8, 28, 1, tzinfo=timezone.utc)
REFUSAL = "⚠️ تحتاج الرسالة مراجعة:\n• سبب تجريبي\nلم تُنشأ توصية ولم تُشغّل محاكاة."


class FakeJobQueue:
    """Public JobQueue interface only (run_once + jobs), like python-telegram-bot 21.4."""

    def __init__(self):
        self._jobs = []

    def run_once(self, callback, when=None, name=None, **kwargs):
        job = NS(name=name, data=kwargs.get("data"))
        self._jobs.append(job)
        return job

    def jobs(self):
        return tuple(self._jobs)

    def get_jobs_by_name(self, name):
        return tuple(job for job in self._jobs if job.name == name)


def draft():
    p = tsh.forward_preview_from_reading("BTCUSDT بيع العقود الآجلة Futures", {
        "asset": "BTCUSDT", "side": "SHORT", "entry": "46568", "stop_loss": "46789.4835",
        "market": "Futures",
        "targets": [{"price": "46464.7842", "close_percent": 100}]},
        451, PUB, {"id": -1009999999999, "title": "Synthetic Test Channel", "message_id": 777})
    p.update(pid=uuid.uuid4().hex[:12], review_only=True, review_actor=ACTOR, review_chat=ACTOR,
             card_message_id=901, form_actor=ACTOR, source_message_id=777)
    return p


def press(p):
    q = NS(data=f"txtrec:cf:{p['pid']}", answer=AsyncMock(), edit_message_text=AsyncMock(),
           message=NS(chat_id=ACTOR, chat=NS(type="private"), message_id=901),
           from_user=NS(id=ACTOR))
    return NS(callback_query=q, effective_chat=NS(id=ACTOR), effective_user=NS(id=ACTOR)), q


def context(p, queue=None):
    return NS(user_data={tsh.PREVIEW_KEY: p},
              bot=NS(send_message=AsyncMock(return_value=NS(message_id=5))),
              job_queue=queue or FakeJobQueue(),
              application=NS(bot_data={}))


def edits_of(q):
    return [c.args[0] for c in q.edit_message_text.await_args_list if c.args]


# --- mandatory 1: a refusal alone keeps the draft ---
@pytest.mark.asyncio
async def test_refusal_alone_keeps_draft(monkeypatch):
    p = draft()
    ctx = context(p)

    async def refusing(update, context, db_session=None, db_user=None, **kwargs):
        await update.message.reply_text(REFUSAL)

    monkeypatch.setattr(hfh, "direct_historical_forward_handler", refusing)
    monkeypatch.setattr(hfh, "record_forward_edit", lambda *a, **k: True)
    update, q = press(p)
    await tsh._handoff_to_historical(update, ctx, object(), NS(id=1), p)
    assert tsh.get_preview(ctx) is p and p["entry"] == "46568"
    assert not tsh.preview_edit_in_progress(p["pid"])  # claim released for retry
    assert not any("بدأت المحاكاة" in e for e in edits_of(q))
    sent = [c.kwargs.get("text", "") for c in ctx.bot.send_message.await_args_list]
    assert len(sent) == 1 and "المسودة باقية" in sent[0]


# --- mandatory 2: refusal + another request's result job keeps the draft, no «بدأت» ---
@pytest.mark.asyncio
async def test_refusal_with_other_request_job_keeps_draft(monkeypatch):
    p = draft()
    ctx = context(p)

    async def refusing_while_other_schedules(update, context, db_session=None, db_user=None,
                                             **kwargs):
        # A concurrent request in the SAME chat schedules its result job during this call;
        # its identity is not this correction request's identity.
        context.job_queue.run_once(
            lambda c: None, when=0, name=f"frictionless-historical:{ACTOR}:42",
            data={"batch_id": 42, "chat_id": ACTOR,
                  "correction_request_id": "another-request-id"})
        # And a plain forward's job (no correction identity at all) in the same chat.
        context.job_queue.run_once(
            lambda c: None, when=0, name=f"frictionless-historical:{ACTOR}:43",
            data={"batch_id": 43, "chat_id": ACTOR})
        await update.message.reply_text(REFUSAL)

    monkeypatch.setattr(hfh, "direct_historical_forward_handler",
                        refusing_while_other_schedules)
    monkeypatch.setattr(hfh, "record_forward_edit", lambda *a, **k: True)
    update, q = press(p)
    await tsh._handoff_to_historical(update, ctx, object(), NS(id=1), p)
    assert tsh.get_preview(ctx) is p and p["entry"] == "46568"  # draft NOT deleted
    assert not tsh.preview_edit_in_progress(p["pid"])
    assert not any("بدأت المحاكاة" in e for e in edits_of(q))  # never shown as started
    sent = [c.kwargs.get("text", "") for c in ctx.bot.send_message.await_args_list]
    assert len(sent) == 1 and "تحتاج الرسالة مراجعة" in sent[0] and "المسودة باقية" in sent[0]


# --- mandatory 3: a matching acknowledgement alone deletes the draft ---
@pytest.mark.asyncio
async def test_matching_job_ack_alone_deletes_draft(monkeypatch):
    p = draft()
    ctx = context(p)
    seen = []

    async def matching_scheduling_only(update, context, db_session=None, db_user=None,
                                       **kwargs):
        # No receipt reply at all: only this request's own result job acknowledges it.
        seen.append(kwargs.get("correction_request_id"))
        context.job_queue.run_once(
            lambda c: None, when=0, name=f"frictionless-historical:{ACTOR}:7",
            data={"batch_id": 7, "chat_id": ACTOR,
                  "correction_request_id": kwargs.get("correction_request_id")})

    monkeypatch.setattr(hfh, "direct_historical_forward_handler", matching_scheduling_only)
    monkeypatch.setattr(hfh, "record_forward_edit", lambda *a, **k: True)
    update, q = press(p)
    await tsh._handoff_to_historical(update, ctx, object(), NS(id=1), p)
    assert seen and seen[0]  # a request identity was minted and passed to the handler
    assert tsh.get_preview(ctx) is None  # consumed exactly once, on its own ack
    assert any("بدأت المحاكاة" in e for e in edits_of(q))


# --- a duplicate acknowledgement for another request does not acknowledge this draft ---
@pytest.mark.asyncio
async def test_mismatched_duplicate_ack_keeps_draft(monkeypatch):
    p = draft()
    bot = NS(send_message=AsyncMock(return_value=NS(message_id=5)))
    ctx = NS(bot=bot, user_data={}, application=NS(bot_data={}), job_queue=FakeJobQueue())
    monkeypatch.setattr(hfh, "record_forward_edit", lambda *a, **k: True)

    async def other_duplicate(update, context, db_session=None, db_user=None, **kwargs):
        return {"accepted": True, "duplicate": True, "batch_id": 7, "receipt_id": 11,
                "correction_request_id": "another-request-id"}

    monkeypatch.setattr(hfh, "direct_historical_forward_handler", other_duplicate)
    with pytest.raises(tsh.HandoffNotAcknowledged, match="المسودة باقية"):
        await tsh.run_historical_handoff(bot, ACTOR, NS(id=ACTOR), object(), NS(id=1), p,
                                         context=ctx)
    assert not tsh.preview_edit_in_progress(p["pid"])  # retry possible


# --- the real queue path carries the identity in job data; name/debounce unchanged ---
@pytest.mark.asyncio
async def test_queue_direct_intake_result_binds_request_id():
    queue = JobQueue()  # the actual python-telegram-bot 21.4 class
    message = NS(chat_id=ACTOR, message_id=901, from_user=NS(id=ACTOR),
                 reply_text=AsyncMock(return_value=NS(message_id=902)))
    ctx = NS(user_data={}, application=NS(bot_data={}), job_queue=queue)
    try:
        await hfh._queue_direct_intake_result(ctx, message, 7,
                                              correction_request_id="req-abc")
        jobs = queue.get_jobs_by_name(f"frictionless-historical:{ACTOR}:7")
        assert len(jobs) == 1
        assert jobs[0].data == {"batch_id": 7, "chat_id": ACTOR,
                                "correction_request_id": "req-abc"}
        # Re-queueing the same batch replaces the one debounced job (no second finalize),
        # and the latest request identity is the one carried.
        await hfh._queue_direct_intake_result(ctx, message, 7,
                                              correction_request_id="req-def")
        jobs = queue.get_jobs_by_name(f"frictionless-historical:{ACTOR}:7")
        assert len(jobs) == 1 and jobs[0].data["correction_request_id"] == "req-def"
        # A plain forward carries no correction identity.
        await hfh._queue_direct_intake_result(ctx, message, 8)
        plain = queue.get_jobs_by_name(f"frictionless-historical:{ACTOR}:8")
        assert len(plain) == 1 and "correction_request_id" not in plain[0].data
    finally:
        for job in queue.jobs():
            job.schedule_removal()
