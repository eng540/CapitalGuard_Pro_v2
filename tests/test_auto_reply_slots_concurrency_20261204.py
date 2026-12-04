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
