"""direct_historical_forward_handler applies the routing contract before anything is staged."""
import asyncio
import inspect
from types import SimpleNamespace

import pytest

from capitalguard.application.services import historical_ai_routing as r
from capitalguard.interfaces.telegram import historical_forwarding_handler as h

RAW = h.direct_historical_forward_handler
while hasattr(RAW, "__wrapped__"):
    RAW = RAW.__wrapped__

NOISE = "TEST ONLY: CG Test Lab private channel verification message. Not a signal."
GOOD = {"status": "success", "data": {"asset": "ETHUSDT", "side": "LONG", "entry": 100, "stop_loss": 90, "targets": [{"price": 110, "close_percent": 100}]}}


class Env:
    def __init__(self, monkeypatch, text, ai=None):
        self.replies, self.staged, self.discovered = [], [], []
        env = self

        class Msg:
            chat_id = 5
            from_user = SimpleNamespace(id=9)

            async def reply_text(s, t, **k):
                env.replies.append(t)
                return SimpleNamespace(message_id=1)

        self.update = SimpleNamespace(message=Msg(), effective_chat=SimpleNamespace(type="private"))
        self.context = SimpleNamespace(user_data={}, job_queue=SimpleNamespace(get_jobs_by_name=lambda n: [], run_once=lambda *a, **k: None))

        class Svc:
            def discover_source(s, *a, **k):
                env.discovered.append(1)
                return SimpleNamespace(id=1)

            def start_or_reuse_auto_batch(s, *a, **k):
                return SimpleNamespace(id=7)

            def stage_direct_message(s, session, **k):
                env.staged.append(k["parsed_payload"])
                return SimpleNamespace(id=1)

        monkeypatch.setattr(h, "FrictionlessIngestionService", Svc)
        monkeypatch.setattr(h, "_origin_details", lambda m: {"source_chat_id": -100, "source_title": "T", "source_username": None})
        monkeypatch.setattr(h, "_forwarded_input", lambda m, user_id, details: SimpleNamespace(raw_text=text, source_message_timestamp=None))

        async def mat(*a, **k):
            return None

        monkeypatch.setattr(h, "_materialize_historical_content", mat)
        if ai is None:
            monkeypatch.delenv("AI_SERVICE_URL", raising=False)
        else:
            monkeypatch.setenv("AI_SERVICE_URL", "http://ai.invalid/ai/parse")
            monkeypatch.setattr(h, "make_http_ai_call", lambda url, uid: ai)

    def run(self):
        asyncio.run(RAW(self.update, self.context, SimpleNamespace(), SimpleNamespace(id=3)))


def test_non_signal_is_rejected_with_nothing_staged_and_no_batch_state(monkeypatch):
    e = Env(monkeypatch, NOISE)
    e.run()
    assert e.staged == [] and e.discovered == [] and e.context.user_data == {} and len(e.replies) == 1


def test_provider_failure_is_a_different_message_and_nothing_is_staged(monkeypatch):
    async def boom(text):
        raise r.AiProviderError("transport")

    a = Env(monkeypatch, NOISE)
    a.run()
    b = Env(monkeypatch, NOISE, ai=boom)
    b.run()
    assert b.staged == [] and b.discovered == [] and len(b.replies) == 1 and b.replies != a.replies


def test_ai_parsed_text_is_staged_with_the_ai_payload(monkeypatch):
    async def ok(text):
        return GOOD

    e = Env(monkeypatch, "eth long in 100 stop 90 target 110 please", ai=ok)
    e.run()
    assert len(e.staged) == 1 and e.staged[0]["asset"] == "ETHUSDT" and e.staged[0]["side"] == "LONG"
    assert e.discovered == [1]


def test_complete_local_signal_is_staged_without_calling_ai(monkeypatch):
    calls = []

    async def ai(text):
        calls.append(1)
        return GOOD

    e = Env(monkeypatch, "BTCUSDT LONG\nEntry: 100\nSL: 90\nTP1: 110\nTP2: 120", ai=ai)
    e.run()
    assert calls == [] and len(e.staged) == 1 and e.staged[0]["asset"] == "BTCUSDT"
