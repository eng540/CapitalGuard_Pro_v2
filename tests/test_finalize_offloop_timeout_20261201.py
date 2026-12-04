"""A hung or slow finalize must never freeze the update loop and must always end with a final reply."""
import asyncio
import time
from contextlib import contextmanager
from types import SimpleNamespace

from capitalguard.interfaces.telegram import historical_forwarding_handler as h


def _ctx():
    return SimpleNamespace(job=SimpleNamespace(data={"batch_id": 1, "chat_id": 2}), user_data={}, bot=SimpleNamespace(), application=SimpleNamespace(bot_data={"auto_slots": {1: {"progress": 77}}}))


def test_hung_finalize_times_out_with_final_message_and_loop_stays_free(monkeypatch):
    sent, ticks = [], []

    @contextmanager
    def blocking_scope():
        time.sleep(1.5)  # a blocking provider/query call; runs in the worker thread
        yield SimpleNamespace()

    async def edit(bot, chat_id, message_id, text, reply_markup=None):
        sent.append(text)
        return True

    monkeypatch.setattr(h, "session_scope", blocking_scope)
    monkeypatch.setattr(h, "_safe_edit_historical_message", edit)
    monkeypatch.setattr(h, "FINALIZE_TIMEOUT_SECONDS", 0.3)

    async def run():
        async def heartbeat():
            for _ in range(10):
                ticks.append(time.monotonic())
                await asyncio.sleep(0.05)

        await asyncio.gather(h._finalize_auto_batch_job(_ctx()), heartbeat())

    asyncio.run(run())
    assert len(sent) == 1 and "أكثر من الحد المسموح" in sent[0]
    gaps = [b - a for a, b in zip(ticks, ticks[1:])]
    assert max(gaps) < 0.3  # the loop kept ticking while the blocking work ran off-loop


def test_finalize_error_still_ends_with_final_message(monkeypatch):
    sent = []

    @contextmanager
    def failing_scope():
        raise RuntimeError("db down")
        yield

    async def edit(bot, chat_id, message_id, text, reply_markup=None):
        sent.append(text)
        return True

    monkeypatch.setattr(h, "session_scope", failing_scope)
    monkeypatch.setattr(h, "_safe_edit_historical_message", edit)
    asyncio.run(h._finalize_auto_batch_job(_ctx()))
    assert len(sent) == 1 and "تعذر تجهيز النتيجة" in sent[0]
