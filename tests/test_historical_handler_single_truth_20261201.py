"""direct_historical_forward_handler under HISTORICAL_AI_ROUTING_MODE=SINGLE_TRUTH: the AI reading is the only record.

The local parser, the old ai parse route and the shadow path are never consulted; provider trouble maps to the visible
states; a needs_review reading stages as PARTIAL with its record stored BEFORE materialization reads it."""
import asyncio
from types import SimpleNamespace

import pytest

from capitalguard.application.services import historical_single_truth as H
from capitalguard.application.services import single_truth_eval as ev
from capitalguard.interfaces.telegram import historical_forwarding_handler as h

RAW = h.direct_historical_forward_handler
while hasattr(RAW, "__wrapped__"):
    RAW = RAW.__wrapped__

GOOD_REPLY = {
    "message_kind": "SIGNAL", "asset": {"value": "ETH", "evidence": "#ETH"}, "entry_kind": "SINGLE",
    "side": {"value": "LONG", "source": "STATED", "evidence": "long"},
    "entries": [{"price": "100", "evidence": "100"}], "stop_loss": {"value": "90", "evidence": "90"},
    "targets": [{"price": "110", "evidence": "110"}], "market": {"value": "FUTURES", "evidence": "futures"},
}
TEXT = "#ETH long futures entry 100 stop 90 target 110"


class Env:
    def __init__(self, monkeypatch, text, reader, media=None, ai_url=True):
        self.replies, self.staged, self.records = [], [], []
        env = self
        if ai_url:
            monkeypatch.setenv("AI_SERVICE_URL", "http://ai.invalid/ai/parse")
        else:
            monkeypatch.delenv("AI_SERVICE_URL", raising=False)
        monkeypatch.setenv("HISTORICAL_AI_ROUTING_MODE", "SINGLE_TRUTH")

        async def fake_reader(t, feedback, client=None):
            r = reader(t, feedback) if callable(reader) else reader
            if isinstance(r, Exception):
                raise r
            return r

        monkeypatch.setattr(ev, "call_reader", fake_reader)

        class Msg:
            chat_id = 5
            message_id = 11
            from_user = SimpleNamespace(id=9)

            async def reply_text(s, t, **k):
                env.replies.append(t)
                return SimpleNamespace(message_id=1)

        self.update = SimpleNamespace(message=Msg(), effective_chat=SimpleNamespace(type="private"), effective_user=SimpleNamespace(id=9), update_id=42)
        self.context = SimpleNamespace(user_data={}, job_queue=SimpleNamespace(get_jobs_by_name=lambda n: [], run_once=lambda *a, **k: None))

        class Svc:
            def discover_source(s, *a, **k):
                return SimpleNamespace(id=1)

            def start_or_reuse_auto_batch(s, *a, **k):
                return SimpleNamespace(id=7)

            def stage_direct_message(s, session, **k):
                env.staged.append(dict(k.get("parsed_payload") or {}))
                return SimpleNamespace(id=1, metadata_json={})

        monkeypatch.setattr(h, "FrictionlessIngestionService", Svc)
        monkeypatch.setattr(h, "_origin_details", lambda m: {"source_chat_id": -100, "source_title": "T", "source_username": None})
        monkeypatch.setattr(h, "_forwarded_input", lambda m, user_id, details: SimpleNamespace(raw_text=text, source_message_timestamp=None, metadata={"media": media} if media else {}))

        async def mat(session, user, receipt, image_result=None):
            pass

        monkeypatch.setattr(h, "_materialize_historical_content", mat)
        monkeypatch.setattr(h, "store_record", lambda session, receipt_id, rec, model: env.records.append(rec) or None)
        # prove the old routes stay untouched under the flag
        monkeypatch.setattr(h, "make_http_ai_call", lambda *a, **k: (_ for _ in ()).throw(AssertionError("old ai route called under SINGLE_TRUTH")))

        class ParserThatShouts:
            def parse(self, t):
                raise AssertionError("local parser ran under SINGLE_TRUTH live routing")

        monkeypatch.setattr(h, "HistoricalParserService", lambda *a, **k: ParserThatShouts())

    def run(self):
        asyncio.run(RAW(self.update, self.context, SimpleNamespace(), SimpleNamespace(id=3)))


def test_clean_reading_stages_the_ai_values_and_the_record_is_stored(monkeypatch):
    e = Env(monkeypatch, TEXT, GOOD_REPLY)
    e.run()
    assert len(e.staged) == 1
    payload = e.staged[0]
    assert str(payload.get("asset")) == "ETH" and str(payload.get("side")) == "LONG"
    assert str(payload.get("entry")) == "100" and str(payload.get("stop_loss")) == "90"
    assert [str(t["price"]) for t in payload.get("targets") or []] == ["110"]
    assert e.records and e.records[0].get("mode") == H.RECORD_MODE and e.records[0].get("needs_review") is False


def test_reader_disabled_is_a_visible_reply_and_nothing_is_staged(monkeypatch):
    e = Env(monkeypatch, TEXT, ev.ReaderDisabled())
    e.run()
    assert e.staged == [] and any("غير مفعّلة" in r for r in e.replies)


def test_update_with_entries_never_stages(monkeypatch):
    upd = {"message_kind": "UPDATE", "asset": {"value": "ETH", "evidence": "#ETH"},
           "side": {"value": None, "source": "NONE", "evidence": ""},
           "entries": [{"price": "100", "evidence": "100"}], "stop_loss": {"value": None, "evidence": ""},
           "targets": [], "market": {"value": None, "evidence": ""}}
    e = Env(monkeypatch, TEXT, lambda t, fb: upd)
    e.run()
    assert e.staged == [] and any("لا تحتوي توصية" in r for r in e.replies)


def test_inferred_side_stages_as_partial_review_with_the_record(monkeypatch):
    inferred = dict(GOOD_REPLY, side={"value": "LONG", "source": "INFERRED_FROM_PRICES", "evidence": ""})
    e = Env(monkeypatch, TEXT, inferred)
    e.run()
    assert len(e.staged) == 1 and e.staged[0].get("side") == "LONG"
    assert e.records and e.records[0].get("needs_review") is True
    assert any(r.get("code") == "SIDE_INFERRED" for r in e.records[0].get("reasons") or [])


def test_image_with_caption_is_refused_plainly_and_never_stages(monkeypatch):
    calls = []

    def counting_reader(t, fb):
        calls.append(t)
        return GOOD_REPLY

    e = Env(monkeypatch, TEXT, counting_reader, media={"file_id": "abc"})
    e.run()
    assert e.staged == [] and e.records == [] and calls == []
    assert any("غير جاهزة" in r for r in e.replies)


def test_image_without_caption_is_refused_plainly_and_the_reader_is_not_called(monkeypatch):
    def shouting_reader(t, fb):
        raise AssertionError("reader called for an image-only message")

    e = Env(monkeypatch, None, shouting_reader, media={"file_id": "abc"})
    e.run()
    assert e.staged == [] and any("غير جاهزة" in r for r in e.replies)


def test_flag_without_ai_service_url_is_a_visible_state_never_a_parser_fallback(monkeypatch):
    e = Env(monkeypatch, TEXT, GOOD_REPLY, ai_url=False)
    e.run()
    assert e.staged == [] and any("غير مهيّأة" in r for r in e.replies)


def test_media_caption_not_signal_refuses_before_reader(monkeypatch):
    calls = []
    e = Env(monkeypatch, TEXT, lambda t, fb: calls.append(t) or {"message_kind": "NOT_SIGNAL"}, media={"file_id": "abc"})
    e.run()
    assert calls == [] and e.staged == [] and any("غير جاهزة" in r for r in e.replies)


def test_media_caption_provider_failure_refuses_before_reader(monkeypatch):
    from capitalguard.application.services.single_truth_extraction import AiProviderError
    calls = []
    e = Env(monkeypatch, TEXT, lambda t, fb: calls.append(t) or AiProviderError("provider_unavailable"), media={"file_id": "abc"})
    e.run()
    assert calls == [] and e.staged == [] and any("غير جاهزة" in r for r in e.replies)


def test_suspect_empty_not_signal_shows_review_notice_without_staging(monkeypatch):
    e = Env(monkeypatch, TEXT, {"message_kind": "NOT_SIGNAL"})
    e.run()
    assert e.staged == [] and e.records == []
    assert len(e.replies) == 1 and "تحتاج الرسالة مراجعة" in e.replies[0]
    assert "غير توصية" in e.replies[0] and "None" not in e.replies[0]
