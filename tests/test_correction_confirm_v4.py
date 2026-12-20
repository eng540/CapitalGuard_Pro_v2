"""Correction-confirm v4: reviewer blockers on v3 (2026-12-20).

1+3) A duplicate AUTO receipt returns the existing result identity and never schedules a
     second presentation (the paper-forwarding duplicate and the PostgreSQL duplicate both
     showed the result twice for one receipt).
2)   Confirmation works with the REAL python-telegram-bot 21.4 JobQueue (__slots__, no
     __dict__): scheduling is observed through its public jobs() interface only, never by
     monkeypatching run_once or reading vars() — that raised TypeError before the handler ran.
4)   Weighted-entry return is measured per leg from its recorded fill price, not the planned
     leg price (gap fill 98 of a planned 100/95 60/40 plan, target 110: +7.35%, not +6.00%).

Synthetic identities only. Isolated tests are not acceptance.
"""
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from telegram.ext import JobQueue

from capitalguard.interfaces.telegram import historical_forwarding_handler as hfh
from capitalguard.interfaces.telegram import text_signal_handler as tsh

ACTOR = 913
PUB = datetime(2026, 12, 20, 8, 28, 1, tzinfo=timezone.utc)


def draft():
    p = tsh.forward_preview_from_reading("BTCUSDT بيع العقود الآجلة Futures", {
        "asset": "BTCUSDT", "side": "SHORT", "entry": "46568", "stop_loss": "46789.4835",
        "market": "Futures",
        "targets": [{"price": "46464.7842", "close_percent": 100}]},
        451, PUB, {"id": -1009999999999, "title": "Synthetic Test Channel", "message_id": 777})
    p.update(pid=uuid.uuid4().hex[:12], review_only=True, review_actor=ACTOR, review_chat=ACTOR,
             card_message_id=901, form_actor=ACTOR, source_message_id=777)
    return p


# --- blocker 2: the real JobQueue (slots object) reaches the handler and proves scheduling ---
@pytest.mark.asyncio
async def test_confirm_with_real_job_queue(monkeypatch):
    queue = JobQueue()  # the actual python-telegram-bot 21.4 class, not a stand-in
    assert not hasattr(queue, "__dict__")  # the shape that broke vars()/monkeypatching
    p = draft()
    bot = NS(send_message=AsyncMock(return_value=NS(message_id=5)))
    ctx = NS(bot=bot, user_data={}, application=NS(bot_data={}), job_queue=queue)
    monkeypatch.setattr(hfh, "record_forward_edit", lambda *a, **k: True)
    reached = []

    async def scheduling_handler(update, context, db_session=None, db_user=None, **kwargs):
        reached.append(True)  # the next handler is actually called (no TypeError before it)
        context.job_queue.run_once(
            lambda c: None, when=3600, name=f"frictionless-historical:{ACTOR}:7",
            data={"batch_id": 7, "chat_id": ACTOR,
                  "correction_request_id": kwargs.get("correction_request_id")},
            chat_id=ACTOR, user_id=ACTOR)

    monkeypatch.setattr(hfh, "direct_historical_forward_handler", scheduling_handler)
    try:
        ack = await tsh.run_historical_handoff(bot, ACTOR, NS(id=ACTOR), object(), NS(id=1), p,
                                               context=ctx)
        assert reached == [True]
        assert ack["accepted"] is True and ack["duplicate"] is False
        assert ack["scheduled"] == [f"frictionless-historical:{ACTOR}:7"]
        assert len(queue.get_jobs_by_name(f"frictionless-historical:{ACTOR}:7")) == 1
    finally:
        for job in queue.jobs():
            job.schedule_removal()


# --- blockers 1+3: duplicate acknowledgement, no second presentation scheduling ---
@pytest.mark.asyncio
async def test_duplicate_ack_without_second_scheduling(monkeypatch):
    queue = JobQueue()
    p = draft()
    bot = NS(send_message=AsyncMock(return_value=NS(message_id=5)))
    ctx = NS(bot=bot, user_data={}, application=NS(bot_data={}), job_queue=queue)
    monkeypatch.setattr(hfh, "record_forward_edit", lambda *a, **k: True)

    async def duplicate_handler(update, context, db_session=None, db_user=None, **kwargs):
        # Exactly what the direct handler now returns for an already-staged AUTO receipt.
        return {"accepted": True, "duplicate": True, "batch_id": 7, "receipt_id": 11,
                "correction_request_id": kwargs.get("correction_request_id")}

    monkeypatch.setattr(hfh, "direct_historical_forward_handler", duplicate_handler)
    ack = await tsh.run_historical_handoff(bot, ACTOR, NS(id=ACTOR), object(), NS(id=1), p,
                                           context=ctx)
    assert ack["accepted"] is True and ack["duplicate"] is True
    assert ack["batch_id"] == 7 and ack["receipt_id"] == 11
    assert ack["scheduled"] == [] and queue.jobs() == ()  # no second display scheduled
    bot.send_message.assert_not_awaited()  # and no second result shown by the handoff


# --- blocker 4: per-leg return from the recorded fill price ---
def _measure(events):
    from capitalguard.application.services.replay_measurement import Levels, measure
    levels = Levels("LONG", Decimal("100"), Decimal("90"), (Decimal("110"),),
                    (Decimal("1"),),
                    entry_levels=((Decimal("100"), Decimal("0.6")),
                                  (Decimal("95"), Decimal("0.4"))))
    return measure(levels, events, [], window_start=PUB)


def test_weighted_gap_fill_return_from_execution_price():
    # Plan 100/95 at 60/40; 60% filled at 98 (gap), 40% never filled; target 110.
    result = _measure([
        {"type": "ACTIVATED", "timestamp": PUB, "price": "98"},
        {"type": "TP1", "timestamp": PUB + timedelta(minutes=5), "price": "110"},
    ])
    assert result["pnl_pct"] == "7.35"  # 0.6 * (110-98)/98 * 100, not 0.6 * (110-100)/100
    assert result["funded_pct"] == "60.00" and result["residual_pct"] == "40.00"
    assert result["entry_price"] == "98.00"
    leg1, leg2 = result["entry_levels"]
    assert leg1["price"] == "100.00" and leg1["fill_price"] == "98.00" and leg1["filled"] is True
    assert leg2["filled"] is False and leg2["fill_price"] is None


def test_weighted_touch_at_both_planned_prices_unchanged():
    result = _measure([
        {"type": "ACTIVATED", "timestamp": PUB, "price": "100"},
        {"type": "ENTRY2", "timestamp": PUB + timedelta(minutes=2), "price": "95"},
        {"type": "TP1", "timestamp": PUB + timedelta(minutes=5), "price": "110"},
    ])
    # 0.6 * 10% + 0.4 * (15/95 * 100)% = 6 + 6.3158 = 12.32
    assert result["pnl_pct"] == "12.32"
    assert result["funded_pct"] == "100.00" and result["realized_pct"] == "100.00"
    assert [leg["fill_price"] for leg in result["entry_levels"]] == ["100.00", "95.00"]


def test_weighted_second_leg_gap_fill_return_from_execution_price():
    # Leg 1 gap-filled at 98, leg 2 gap-filled at 93 (planned 95), target 110.
    result = _measure([
        {"type": "ACTIVATED", "timestamp": PUB, "price": "98"},
        {"type": "ENTRY2", "timestamp": PUB + timedelta(minutes=2), "price": "93"},
        {"type": "TP1", "timestamp": PUB + timedelta(minutes=5), "price": "110"},
    ])
    # 0.6 * (12/98) + 0.4 * (17/93), in percent = 7.3469 + 7.3118 = 14.66
    assert result["pnl_pct"] == "14.66"
    assert [leg["fill_price"] for leg in result["entry_levels"]] == ["98.00", "93.00"]
