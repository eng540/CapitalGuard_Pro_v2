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
    def __init__(self, monkeypatch, text, ai=None, media=None, image=None):
        self.replies, self.staged, self.discovered, self.quoted = [], [], [], []
        monkeypatch.setattr(h.HistoricalForwardingService, "is_finished_single_redelivery", lambda *args: False)
        env = self

        class Msg:
            chat_id = 5
            message_id = 11
            from_user = SimpleNamespace(id=9)

            async def reply_text(s, t, **k):
                env.replies.append(t)
                env.quoted.append(bool(k.get("reply_parameters") and k["reply_parameters"].message_id == s.message_id and k["reply_parameters"].allow_sending_without_reply))
                return SimpleNamespace(message_id=1)

        # A session the owner-controls gate can read: no persisted row means
        # the surface default (open). A bare namespace made the gate refuse
        # declared-unavailable before routing ever ran.
        self.session = SimpleNamespace(
            get=lambda model, pk, **k: None, rollback=lambda: None, commit=lambda: None)
        self.update = SimpleNamespace(message=Msg(), effective_chat=SimpleNamespace(type="private"))
        self.context = SimpleNamespace(user_data={}, job_queue=SimpleNamespace(get_jobs_by_name=lambda n: [], run_once=lambda *a, **k: None))

        class Svc:
            def stage_owned_direct_intake(s, session, **k):
                env.staged.append(k["parsed_payload"])
                env.discovered.append(1)
                return SimpleNamespace(id=7), SimpleNamespace(id=1), True

        monkeypatch.setattr(h, "FrictionlessIngestionService", Svc)
        monkeypatch.setattr(h, "_origin_details", lambda m: {"source_chat_id": -100, "source_title": "T", "source_username": None})
        monkeypatch.setattr(h, "_forwarded_input", lambda m, user_id, details: SimpleNamespace(raw_text=text, source_message_timestamp=None, metadata={"media": media}))

        self.materialized = []

        async def mat(session, user, receipt, image_result=None):
            env.materialized.append(image_result)

        class Img:
            calls = 0

            async def parse_image_from_file_id(s, uid, fid, **kw):
                Img.calls += 1
                if isinstance(image, Exception):
                    raise image
                return image

        self.img = Img
        monkeypatch.setattr(h, "ImageParsingService", Img)

        monkeypatch.setattr(h, "_materialize_historical_content", mat)
        if ai is None:
            monkeypatch.delenv("AI_SERVICE_URL", raising=False)
        else:
            monkeypatch.setenv("AI_SERVICE_URL", "http://ai.invalid/ai/parse")
            monkeypatch.setattr(h, "make_http_ai_call", lambda url, uid, **k: ai)

    def run(self):
        asyncio.run(RAW(self.update, self.context, self.session, SimpleNamespace(id=3)))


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


def test_complete_text_signal_is_always_read_by_the_ai_never_by_a_local_reader(monkeypatch):  # owner 50594998
    calls = []

    async def ai(text):
        calls.append(1)
        return {"status": "success", "data": {**GOOD["data"], "targets": [{"price": 110}, {"price": 120}]}}

    e = Env(monkeypatch, "BTCUSDT LONG\nEntry: 100\nSL: 90\nTP1: 110\nTP2: 120", ai=ai)
    e.run()
    assert calls == [1] and len(e.staged) == 1 and e.staged[0]["asset"] == "ETHUSDT"  # the AI payload, not a local parse


PHOTO = {"media_type": "PHOTO", "file_id": "F1"}
IMG_OK = {"status": "success", "data": {"asset": "ETHUSDT", "side": "LONG", "entry": "100", "stop_loss": "90", "targets": [{"price": "110"}]}}


def test_photo_without_signal_is_rejected_before_staging(monkeypatch):
    e = Env(monkeypatch, "", media=PHOTO, image={"status": "error", "error": "no"})
    e.run()
    assert e.staged == [] and e.discovered == [] and e.context.user_data == {} and e.img.calls == 1 and len(e.replies) == 1


def test_photo_provider_failure_has_its_own_message_and_nothing_is_staged(monkeypatch):
    a = Env(monkeypatch, "", media=PHOTO, image={"status": "error", "error": "no"})
    a.run()
    for bad in ({"status": "error", "error_code": "ai_unreachable", "error": "x"}, {"status": "error", "error_code": "validation_error"}, RuntimeError("SECRET")):
        b = Env(monkeypatch, "", media=PHOTO, image=bad)
        b.run()
        assert b.staged == [] and b.discovered == [] and len(b.replies) == 1 and b.replies != a.replies


def test_photo_with_usable_data_is_staged_and_the_same_result_is_reused_for_materialization(monkeypatch):
    e = Env(monkeypatch, "", media=PHOTO, image=IMG_OK)
    e.run()
    assert e.discovered == [1] and e.img.calls == 1 and e.materialized == [IMG_OK]


def test_photo_whose_caption_is_a_complete_signal_does_not_need_the_image_call_before_staging(monkeypatch):
    async def ok(text):
        return GOOD

    e = Env(monkeypatch, "BTCUSDT LONG\nEntry: 100\nSL: 90\nTP1: 110\nTP2: 120", ai=ok, media=PHOTO, image=IMG_OK)
    e.run()
    assert e.discovered == [1] and e.img.calls == 0 and e.materialized == [None]


def test_photo_with_non_signal_caption_is_judged_by_the_image_not_the_caption(monkeypatch):
    e = Env(monkeypatch, NOISE, media=PHOTO, image=IMG_OK)
    e.run()
    assert e.discovered == [1] and e.materialized == [IMG_OK]


def _real_materialize_env(monkeypatch, parse_calls):
    class Img:
        async def parse_image_from_file_id(self, uid, fid, **kw):
            parse_calls.append(fid)
            return {"status": "success", "data": {"asset": "X"}}

    class Fwd:
        def __init__(self):
            self.message_foundation_service = SimpleNamespace(record_receipt=lambda s, receipt: SimpleNamespace(id=1))

    class Sem:
        def materialize_revision(self, session, **k):
            self.k = k
            return {"ok": True}

    seen = {}

    class SemSpy(Sem):
        def materialize_revision(self, session, **k):
            seen.update(k)
            return {"ok": True}

    monkeypatch.setattr(h, "ImageParsingService", Img)
    monkeypatch.setattr(h, "HistoricalForwardingService", Fwd)
    monkeypatch.setattr(h, "HistoricalSemanticMaterializationService", SemSpy)
    receipt = SimpleNamespace(validation_status="STAGED", id=1, metadata_json={"media": {"file_id": "F1"}, "intake_mode": "DIRECT_AUTO"}, source_message_id=1, source_chat_id=-1)
    session = SimpleNamespace(flush=lambda: None)
    return receipt, session, seen


def test_real_materialize_does_not_call_the_image_service_again_when_a_result_is_supplied(monkeypatch):
    calls = []
    receipt, session, seen = _real_materialize_env(monkeypatch, calls)
    supplied = {"status": "success", "data": {"asset": "SUPPLIED"}}
    asyncio.run(h._materialize_historical_content(session, SimpleNamespace(id=3), receipt, image_result=supplied))
    assert calls == [] and seen["image_result"] is supplied


def test_real_materialize_calls_the_image_service_once_when_no_result_is_supplied(monkeypatch):
    calls = []
    receipt, session, seen = _real_materialize_env(monkeypatch, calls)
    asyncio.run(h._materialize_historical_content(session, SimpleNamespace(id=3), receipt))
    assert calls == ["F1"] and seen["image_result"]["data"]["asset"] == "X"


def test_busy_provider_photo_reply_names_the_cause_and_notes_a_non_signal_caption(monkeypatch):
    import functools

    monkeypatch.setattr(h, "route_image", functools.partial(r.route_image, retry_delay=0))

    async def no_signal(text):
        return {"status": "error", "error_code": "no_signal", "error": "no signal"}

    busy = {"status": "error", "error_code": "provider_unavailable"}
    with_caption = Env(monkeypatch, NOISE, ai=no_signal, media=PHOTO, image=busy)
    with_caption.run()
    no_caption = Env(monkeypatch, "", media=PHOTO, image=busy)
    no_caption.run()
    for e in (with_caption, no_caption):
        assert e.staged == [] and e.discovered == [] and len(e.replies) == 1
        assert "مشغولة" in e.replies[0] and "غير متاحة" not in e.replies[0]
        assert e.img.calls == 2  # one automatic retry
    assert "نص الرسالة لا يحتوي توصية" in with_caption.replies[0]
    assert "نص الرسالة لا يحتوي توصية" not in no_caption.replies[0]


def test_ai_service_503_from_the_real_image_service_is_retried_and_worded_as_busy(monkeypatch):
    """End to end through the real ImageParsingService mapping: the ai-service answers HTTP 503 (every route busy)."""
    import functools
    import httpx
    from capitalguard.application.services import image_parsing_service as ips

    monkeypatch.setattr(h, "route_image", functools.partial(r.route_image, retry_delay=0))
    monkeypatch.setenv("AI_SERVICE_SHARED_SECRET", "test-shared-secret-historical-20261227")
    posts = []

    class Svc(ips.ImageParsingService):
        def __init__(self):
            self.parse_image_url = "http://ai.invalid/ai/parse_image"

            class C:
                async def post(s, url, json=None, headers=None, **kwargs):
                    posts.append(headers)
                    return httpx.Response(503, json={"detail": "x"}, request=httpx.Request("POST", url))

            self.http_client = C()

        async def _get_telegram_file_url(self, file_id):
            return "https://api.telegram.org/file/botX/p.jpg"

    e = Env(monkeypatch, "", media=PHOTO, image={"status": "error", "error": "no"})
    monkeypatch.setattr(h, "ImageParsingService", Svc)
    e.run()
    assert posts == [{"X-AI-Service-Key": "test-shared-secret-historical-20261227"}] * 2 and len(e.replies) == 1
    assert "مشغولة" in e.replies[0] and "غير متاحة" not in e.replies[0]


def _queueing_env(monkeypatch, text, media, image, ai=None):
    import functools

    monkeypatch.setattr(h, "route_image", functools.partial(r.route_image, retry_delay=0))
    e = Env(monkeypatch, text, ai=ai, media=media, image=image)
    e.update.update_id = 77
    e.update.effective_user = SimpleNamespace(id=9)
    e.update.to_dict = lambda: {"update_id": 77}
    return e


BUSY = {"status": "error", "error_code": "provider_unavailable"}


def test_provider_failure_queues_the_message_and_sends_one_processing_note_not_a_failure(monkeypatch, db_session):
    from capitalguard.application.services import ai_retry_queue as q
    from capitalguard.interfaces.telegram import historical_ai_retry as hr

    e = _queueing_env(monkeypatch, "", PHOTO, BUSY)
    asyncio.run(RAW(e.update, e.context, db_session, SimpleNamespace(id=3)))
    assert e.replies == [hr.PROCESSING_NOTE] and e.staged == [] and e.discovered == []
    assert q.get_by_update_id(db_session, 77).status == q.QUEUED


def test_text_provider_failure_is_queued_too(monkeypatch, db_session):
    from capitalguard.application.services import ai_retry_queue as q
    from capitalguard.interfaces.telegram import historical_ai_retry as hr

    async def boom(text):
        raise r.AiProviderError("transport")

    e = _queueing_env(monkeypatch, NOISE, None, None, ai=boom)
    asyncio.run(RAW(e.update, e.context, db_session, SimpleNamespace(id=3)))
    assert e.replies == [hr.PROCESSING_NOTE] and q.get_by_update_id(db_session, 77) is not None


def test_a_real_non_signal_is_still_answered_immediately_and_not_queued(monkeypatch, db_session):
    from capitalguard.application.services import ai_retry_queue as q

    e = _queueing_env(monkeypatch, "", PHOTO, {"status": "error", "error": "no signal"})
    asyncio.run(RAW(e.update, e.context, db_session, SimpleNamespace(id=3)))
    assert len(e.replies) == 1 and "لا تحتوي" in e.replies[0] and q.get_by_update_id(db_session, 77) is None


def test_failure_during_a_retry_is_silent_and_marks_the_job_for_another_try(monkeypatch, db_session):
    from capitalguard.application.services import ai_retry_queue as q
    from capitalguard.interfaces.telegram import historical_ai_retry as hr

    e = _queueing_env(monkeypatch, "", PHOTO, BUSY)
    state = {"defer": False}
    tok = hr.RETRY_STATE.set(state)
    try:
        asyncio.run(RAW(e.update, e.context, db_session, SimpleNamespace(id=3)))
    finally:
        hr.RETRY_STATE.reset(tok)
    assert state["defer"] is True and e.replies == [] and e.staged == [] and q.get_by_update_id(db_session, 77) is None


def test_queue_unavailable_falls_back_to_the_honest_failure_reply(monkeypatch):
    e = _queueing_env(monkeypatch, "", PHOTO, BUSY)
    asyncio.run(RAW(e.update, e.context, e.session, SimpleNamespace(id=3)))  # reads the owner gate, cannot queue
    assert len(e.replies) == 1 and "مشغولة" in e.replies[0]


def test_retry_that_succeeds_marks_the_job_done_in_the_staging_transaction(monkeypatch, db_session):
    from capitalguard.application.services import ai_retry_queue as q
    from capitalguard.interfaces.telegram import historical_ai_retry as hr

    job = q.enqueue(db_session, update_id=88, chat_id=5, telegram_user_id=9, update_json={"u": 1})
    db_session.query(q.AiRetryJob).filter_by(id=job.id).update({"status": q.RUNNING})
    db_session.flush()
    e = _queueing_env(monkeypatch, "", PHOTO, GOOD)
    tok = hr.RETRY_STATE.set({"defer": False, "job_id": job.id, "marked": False})
    try:
        asyncio.run(RAW(e.update, e.context, db_session, SimpleNamespace(id=3)))
    finally:
        hr.RETRY_STATE.reset(tok)
    db_session.expire_all()
    assert e.staged and db_session.get(q.AiRetryJob, job.id).status == q.DONE


def test_an_all_empty_extraction_is_never_saved_it_is_queued_as_not_read(monkeypatch, db_session):
    from capitalguard.application.services import ai_retry_queue as q
    from capitalguard.interfaces.telegram import historical_ai_retry as hr

    empty = r.RoutingDecision("AI_PARSED", True, "PARTIAL", "x", {"asset": None, "side": None, "entry": None, "stop_loss": None, "targets": []})

    async def fake_route_text(local, text, ai_call, *a, **k):
        return empty, []

    monkeypatch.setattr(h, "route_text_ai_first_verified", fake_route_text)
    e = _queueing_env(monkeypatch, "some analyst post", None, None, ai=lambda t: None)
    asyncio.run(RAW(e.update, e.context, db_session, SimpleNamespace(id=3)))
    assert e.staged == [] and e.discovered == [] and e.replies == [hr.PROCESSING_NOTE]
    assert q.get_by_update_id(db_session, 77) is not None


def _empty_retry(monkeypatch, db_session, attempts):
    from capitalguard.interfaces.telegram import historical_ai_retry as hr

    empty = r.RoutingDecision("AI_PARSED", True, "PARTIAL", "x", {"asset": None, "side": None, "entry": None, "stop_loss": None, "targets": []})

    async def fake_route_text(local, text, ai_call, *a, **k):
        return empty, []

    monkeypatch.setattr(h, "route_text_ai_first_verified", fake_route_text)
    e = _queueing_env(monkeypatch, "just a chat post", None, None, ai=lambda t: None)
    state = {"defer": False, "job_id": None, "marked": False, "attempts": attempts}
    tok = hr.RETRY_STATE.set(state)
    try:
        asyncio.run(RAW(e.update, e.context, db_session, SimpleNamespace(id=3)))
    finally:
        hr.RETRY_STATE.reset(tok)
    return e, state


def test_empty_read_gets_exactly_one_retry_then_a_plain_non_signal_verdict(monkeypatch, db_session):
    e, state = _empty_retry(monkeypatch, db_session, attempts=1)  # first retry run: another try is allowed
    assert state["defer"] is True and e.replies == [] and e.staged == []
    e, state = _empty_retry(monkeypatch, db_session, attempts=2)  # second run: final verdict, nothing saved
    assert state["defer"] is False and e.staged == [] and e.discovered == []
    assert len(e.replies) == 1 and "لا تحتوي توصية" in e.replies[0] and "مشغولة" not in e.replies[0] and "أعد" not in e.replies[0]


def test_card_data_uses_the_accepted_reading_when_local_and_projection_are_empty():
    from decimal import Decimal as D
    reading = h._json_safe_reading({"asset": "BTCUSDT", "side": "SHORT", "entry": D("96000"), "stop_loss": D("98000.00"),
                                     "targets": [{"price": D("95000"), "close_percent": 20.0}], "junk": object()})
    assert reading == {"asset": "BTCUSDT", "side": "SHORT", "entry": "96000", "stop_loss": "98000",
                       "targets": [{"price": "95000", "close_percent": 20.0}]}
    import json
    json.dumps(reading)  # JSON-safe
    shown = h._card_data_with_reading({}, {"asset": None, "entry": None, "targets": [], "market": "FUTURES"}, reading, "")
    assert shown["asset"] == "BTCUSDT" and shown["entry"] == "96000" and shown["stop_loss"] == "98000"
    assert shown["market"] == "FUTURES" and shown["semantic_status"] == h.READING_STATUS
    # sources are never mixed: a local entry or an extra local field never reaches a card that has a reading
    local = {"asset": "BTC", "entry": "95999", "leverage": "5", "financial_outcome": {"status": "X"}}
    both = h._card_data_with_reading(local, {"entry": "1", "market": "FUTURES"}, {"asset": "BTCUSDT", "side": "SHORT"}, "SUCCESS")
    assert both == {"asset": "BTCUSDT", "side": "SHORT", "market": "FUTURES", "semantic_status": "READING"}
    # no reading: the data is untouched
    assert h._card_data_with_reading(local, {}, {}, "") is local
    # a card state for READING is not "complete and verified": it carries the review marker through the adapter
    from capitalguard.interfaces.telegram.presentation_adapter import build_single_result_card
    card = build_single_result_card(shown, temporal_route="HISTORICAL_CANDIDATE", internal_status="PARSED", substatus=shown["semantic_status"], needs_review=True)
    assert "تحتاج مراجعة" in card.text


def test_the_reading_is_stored_only_for_a_staged_decision():
    src = open(h.__file__, encoding="utf-8").read()
    assert 'decision.stage and decision.data and getattr(receipt, "id", None)' in src


def _no_origin(monkeypatch):
    monkeypatch.setattr(h, "_origin_details", lambda m: {"source_chat_id": None, "source_title": None, "source_username": None})


def test_typed_signal_without_channel_replies_with_the_reading_and_stages_nothing(monkeypatch):
    async def ok(text):
        return {"status": "success", "data": {"asset": "BTCUSDT", "side": "LONG", "entry": 60000, "stop_loss": 59500, "targets": [{"price": 60500}, {"price": 61000}]}}

    e = Env(monkeypatch, "BTCUSDT LONG entry 60000 stop 59500 tp 60500 61000", ai=ok)
    _no_origin(monkeypatch)
    e.run()
    assert e.staged == [] and e.discovered == []
    assert len(e.replies) == 1
    t = e.replies[0]
    assert "BTCUSDT" in t and "60000" in t and "59500" in t and "61000" in t and "LONG" in t
    assert "لم تُحفظ" in t                      # honest: a reading only, never staged or executed


def test_typed_non_signal_without_channel_gets_the_plain_verdict(monkeypatch):
    async def no_signal(text):
        return {"status": "error", "error_code": "no_signal", "error": "no signal"}

    e = Env(monkeypatch, "what is the price of bitcoin today?", ai=no_signal)
    _no_origin(monkeypatch)
    e.run()
    assert e.staged == [] and len(e.replies) == 1 and "لا تحتوي توصية" in e.replies[0]


def test_unverified_reading_text_never_prints_placeholders_as_values():
    t = h.unverified_reading_text({"asset": "SOLUSDT", "side": "SHORT", "entry": 150, "stop_loss": 155,
                                   "targets": [{"price": 145}, {"price": 140}, 135]})
    assert "1) 145  2) 140  3) 135" in t and "المصدر" not in t


def test_checked_reading_enforces_the_schema_before_anything_is_shown():
    ok = h.checked_reading({"asset": "btcusdt", "side": "buy", "entry": "100", "stop_loss": 90, "targets": [110, {"price": 120}]})
    assert ok["asset"] == "BTCUSDT" and ok["side"] == "LONG" and len(ok["targets"]) == 2
    for bad in ({"asset": "BTC", "side": "UP"}, {"entry": "soon"}, {"entry": float("nan")}, {"targets": "1,2"},
                {"targets": [1, None]}, {"asset": {"x": 1}}, {}, None, {"asset": None, "targets": []}):
        assert h.checked_reading(bad) is None


def test_image_without_channel_shows_the_data_not_the_envelope(monkeypatch):
    img = {"status": "success", "data": {"asset": "ZKCUSDT", "side": "LONG", "entry": 0.15, "stop_loss": 0.14, "targets": [0.17]}}
    e = Env(monkeypatch, "", media={"file_id": "f"}, image=img)
    _no_origin(monkeypatch)
    e.run()
    assert e.staged == [] and len(e.replies) == 1 and "ZKCUSDT" in e.replies[0] and "0.17" in e.replies[0]
    assert "status" not in e.replies[0] and "__" not in e.replies[0]


def test_every_reply_of_the_direct_handler_quotes_its_source_message(monkeypatch):
    for text in (NOISE, "ETH long entry 100 sl 90 tp 110"):
        e = Env(monkeypatch, text, ai=None)
        e.run()
        assert e.replies and all(q is True for q in e.quoted), (text, e.quoted)


def test_card_fallback_send_quotes_and_survives_a_deleted_original():
    import asyncio as _a
    sent = []

    class Bot:
        async def send_message(self, **k):
            sent.append(k)

    _a.run(h._send_historical_html(Bot(), chat_id=5, text="x", reply_to_message_id=11))
    assert sent[0]["reply_to_message_id"] == 11 and sent[0]["allow_sending_without_reply"] is True
