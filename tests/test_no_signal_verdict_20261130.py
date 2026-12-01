"""Shortened no-signal verdict (operational decision under owner delegation, 2026-11-30, see CG todo):

After >=3 queue retries where >=2 independent AI routes read the image and found no complete signal and every other
route only failed busy (429/503), the bot sends one plain agreed verdict quoting the original message. The job keeps
retrying; a later success still replies as a follow-up. Offline, fakes only.
"""
import asyncio
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from telegram import Update

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ai_service"))

from services import image_parser, parsing_manager  # noqa: E402
from services.provider_router import ProviderRoute, ProviderRouter  # noqa: E402
import tests.test_vision_route_same_url_failover as v  # noqa: E402

from capitalguard.application.services import ai_retry_queue as q  # noqa: E402
from capitalguard.application.services import image_parsing_service as ips  # noqa: E402
from capitalguard.application.services.historical_ai_routing import PROVIDER_FAILURE, route_image  # noqa: E402
from capitalguard.infrastructure.db.models.ai_retry_job import AiRetryJob  # noqa: E402
from capitalguard.interfaces.telegram import historical_ai_retry as hr  # noqa: E402

URL = "https://integrate.api.nvidia.com/v1/chat/completions"
T0 = datetime(2026, 11, 30, 12, 0, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _explicit_retry_release(monkeypatch):
    monkeypatch.setenv("AI_RETRY_RELEASE_ENABLED", "1")
    monkeypatch.setenv("AI_RETRY_MAX_AGE_SECONDS", "999999999")


def _body(obj):
    return {"choices": [{"message": {"content": json.dumps(obj)}}]}


def _prose(text):
    return {"choices": [{"message": {"content": text}}]}


MISSING = (True, _body({"error": "Missing required fields."}), 200, "")
PROSE = (True, _prose("no trade signal visible in this chart"), 200, "")
MALFORMED = (True, _body({"asset": 123, "side": "LONG"}), 200, "")  # wrong types: malformed, NOT a no-signal verdict
DOWN503 = (False, None, 503, "")
LIMITED = (False, None, 429, "")
DOWN500 = (False, None, 500, "")


def _setup(monkeypatch, replies):
    routes = tuple(ProviderRoute("nvidia", f"m{i}", URL, "k-test", "openai", frozenset({"vision"}), 10 * (i + 1), f"r{i}")
                   for i in range(len(replies)))
    router = ProviderRouter(routes)

    async def post(url, headers, payload):
        return replies[int(payload["model"][1:])]

    monkeypatch.setattr(image_parser, "get_provider_router", lambda: router)
    monkeypatch.setattr(image_parser, "router_enabled", lambda: True)
    monkeypatch.setattr(image_parser, "_post_with_retries", post)
    monkeypatch.setattr(image_parser.httpx, "AsyncClient", lambda *a, **k: v._Client())


def _run_vision():
    return asyncio.run(image_parser.parse_with_vision("https://example.invalid/synthetic.png"))


# ---- ai-service: the evidence count ----

def test_two_no_signal_readings_and_one_503_carry_the_count(monkeypatch):
    _setup(monkeypatch, [MISSING, MISSING, DOWN503])
    out = _run_vision()
    assert out == {"__error_code__": "provider_unavailable", "no_signal_routes": 2}


def test_a_429_in_the_mix_keeps_rate_limited_and_still_carries_the_count(monkeypatch):
    _setup(monkeypatch, [MISSING, MISSING, LIMITED])
    out = _run_vision()
    assert out == {"__error_code__": "provider_rate_limited", "no_signal_routes": 2}


def test_prose_and_missing_fields_are_both_no_signal_readings(monkeypatch):
    _setup(monkeypatch, [PROSE, MISSING, DOWN503])
    out = _run_vision()
    assert out["no_signal_routes"] == 2


def test_one_reading_is_not_enough(monkeypatch):
    _setup(monkeypatch, [MISSING, DOWN503, DOWN503])
    out = _run_vision()
    assert out == {"__error_code__": "provider_unavailable"} and "no_signal_routes" not in out


def test_a_500_failure_blocks_the_count(monkeypatch):
    _setup(monkeypatch, [MISSING, MISSING, DOWN500])
    out = _run_vision()
    assert "no_signal_routes" not in out


def test_a_malformed_2xx_route_is_not_a_no_signal_reading(monkeypatch):
    _setup(monkeypatch, [MISSING, MALFORMED, DOWN503, DOWN503])
    out = _run_vision()
    assert "no_signal_routes" not in out


def test_all_routes_answering_no_signal_stays_a_plain_content_verdict(monkeypatch):
    _setup(monkeypatch, [MISSING, MISSING])
    assert _run_vision() == {"__error_code__": "no_signal"}  # definitive: handled as NON_SIGNAL, no queue


def test_parsing_manager_carries_the_count(monkeypatch):
    async def fake(image_url):
        return {"__error_code__": "provider_unavailable", "no_signal_routes": 3}

    monkeypatch.setattr(parsing_manager.image_parser, "parse_with_vision", fake)
    out = asyncio.run(parsing_manager.ParsingManager(user_id=1, image_url="https://example.invalid/x.png").analyze_image())
    assert out["error_code"] == "provider_unavailable" and out["no_signal_routes"] == 3


def test_endpoint_503_carries_the_header_only_with_the_count(monkeypatch):
    import main as ai_main

    class _Mgr:
        def __init__(self, **kwargs):
            pass

        async def analyze_image(self):
            return {"status": "error", "error_code": "provider_unavailable", "error": "x", "no_signal_routes": 4}

    monkeypatch.setattr(ai_main, "ParsingManager", _Mgr)
    from schemas import ImageParseRequest

    with pytest.raises(ai_main.HTTPException) as ei:
        asyncio.run(ai_main.parse_trade_image(ImageParseRequest(user_id=1, image_url="https://example.invalid/x.png")))
    assert ei.value.status_code == 503 and ei.value.headers["X-No-Signal-Routes"] == "4"

    class _Mgr2(_Mgr):
        async def analyze_image(self):
            return {"status": "error", "error_code": "provider_unavailable", "error": "x", "no_signal_routes": 1}

    monkeypatch.setattr(ai_main, "ParsingManager", _Mgr2)
    with pytest.raises(ai_main.HTTPException) as ei2:
        asyncio.run(ai_main.parse_trade_image(ImageParseRequest(user_id=1, image_url="https://example.invalid/x.png")))
    assert "X-No-Signal-Routes" not in ei2.value.headers


# ---- bot client: header into the error dict ----

def _svc(monkeypatch, handler):
    import httpx

    monkeypatch.setattr(ips, "BOT_TOKEN", "123456:T")
    monkeypatch.setattr(ips, "TELEGRAM_API_BASE", "https://api.telegram.org/bot123456:T")
    monkeypatch.setattr(ips, "AI_SERVICE_URL", "http://ai.invalid/ai/parse")
    s = ips.ImageParsingService()
    s.http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return s


def test_bot_client_reads_the_header_on_503(monkeypatch):
    import httpx

    def handler(request):
        if "getFile" in request.url.path:
            return httpx.Response(200, json={"ok": True, "result": {"file_path": "p/x.jpg"}})
        return httpx.Response(503, json={"detail": "busy"}, headers={"X-No-Signal-Routes": "3"})

    out = asyncio.run(_svc(monkeypatch, handler).parse_image_from_file_id(1, "FILE"))
    assert out["error_code"] == "provider_unavailable" and out["no_signal_routes"] == 3


def test_bot_client_ignores_a_missing_or_bad_header(monkeypatch):
    import httpx

    def handler(request):
        if "getFile" in request.url.path:
            return httpx.Response(200, json={"ok": True, "result": {"file_path": "p/x.jpg"}})
        return httpx.Response(503, json={"detail": "busy"})

    out = asyncio.run(_svc(monkeypatch, handler).parse_image_from_file_id(1, "FILE"))
    assert out["error_code"] == "provider_unavailable" and "no_signal_routes" not in out


# ---- routing: the count reaches the decision ----

def test_route_image_carries_the_count_on_provider_failure():
    async def call():
        return {"status": "error", "error_code": "provider_unavailable", "no_signal_routes": 2}

    d = asyncio.run(route_image(call, retry_delay=100.0))  # retry_delay > deadline: first result returned as is
    assert d.outcome == PROVIDER_FAILURE and d.no_signal_routes == 2


def test_route_image_defaults_to_zero_without_the_count():
    async def call():
        return {"status": "error", "error_code": "provider_unavailable"}

    d = asyncio.run(route_image(call, retry_delay=100.0))
    assert d.outcome == PROVIDER_FAILURE and d.no_signal_routes == 0


# ---- retry queue: the verdict goes out once, from the 3rd retry, and the job keeps retrying ----

class _Msg:
    chat_id = 5
    message_id = 11

    def __init__(self):
        self.sent = []

    async def reply_text(self, t, **k):
        self.sent.append(t)


def _run_job(monkeypatch, db_session, handler, attempts, last_error=None):
    from contextlib import contextmanager

    job = q.enqueue(db_session, update_id=11, chat_id=5, telegram_user_id=9, update_json={"update_id": 11}, now=T0)
    db_session.query(AiRetryJob).filter_by(id=job.id).update(
        {"status": q.RUNNING, "attempts": attempts, "last_error_code": last_error})
    db_session.flush()
    db_session.expire_all()
    msg = _Msg()

    @contextmanager
    def scope():
        yield db_session

    monkeypatch.setattr(hr, "session_scope", scope)
    monkeypatch.setattr(Update, "de_json", classmethod(lambda cls, data, bot: SimpleNamespace(message=msg, update_id=11)))
    from capitalguard.interfaces.telegram import historical_forwarding_handler as h
    monkeypatch.setattr(h, "direct_historical_forward_handler", handler)
    ctx = SimpleNamespace(job=SimpleNamespace(data={"job_id": job.id}), bot=None)
    asyncio.run(hr.retry_job_callback(ctx))
    db_session.expire_all()
    return db_session.get(AiRetryJob, job.id), msg


async def _defer_with_evidence(update, context):
    st = hr.RETRY_STATE.get()
    st["defer"] = True
    st["no_signal_routes"] = 2


async def _defer_without_evidence(update, context):
    st = hr.RETRY_STATE.get()
    st["defer"] = True
    st["no_signal_routes"] = 0


async def _success(update, context):
    return None


def test_third_retry_with_two_no_signal_readings_sends_the_agreed_verdict_and_keeps_retrying(monkeypatch, db_session):
    j, msg = _run_job(monkeypatch, db_session, _defer_with_evidence, attempts=3)
    assert msg.sent == [hr.NO_SIGNAL_VERDICT]
    assert j.status == q.QUEUED and j.last_error_code == hr.VERDICT_SENT  # kept, still retrying


def test_the_verdict_goes_out_only_once(monkeypatch, db_session):
    j, msg = _run_job(monkeypatch, db_session, _defer_with_evidence, attempts=4, last_error=hr.VERDICT_SENT)
    assert msg.sent == [] and j.status == q.QUEUED and j.last_error_code == hr.VERDICT_SENT


def test_the_second_retry_is_too_early_for_the_verdict(monkeypatch, db_session):
    j, msg = _run_job(monkeypatch, db_session, _defer_with_evidence, attempts=2)
    assert msg.sent == [] and j.last_error_code == "PROVIDER_FAILURE"


def test_fewer_than_two_readings_means_silence(monkeypatch, db_session):
    j, msg = _run_job(monkeypatch, db_session, _defer_without_evidence, attempts=5)
    assert msg.sent == [] and j.last_error_code == "PROVIDER_FAILURE"


def test_a_later_success_marks_done_without_any_verdict(monkeypatch, db_session):
    j, msg = _run_job(monkeypatch, db_session, _success, attempts=6, last_error=hr.VERDICT_SENT)
    assert j.status == q.DONE and msg.sent == []  # the card itself is the follow-up


def test_defer_provider_failure_stores_the_evidence_in_the_retry_state(db_session):
    u = SimpleNamespace(update_id=7, message=_Msg(), effective_user=SimpleNamespace(id=9), to_dict=lambda: {})
    state = {"defer": False}
    tok = hr.RETRY_STATE.set(state)
    try:
        assert asyncio.run(hr.defer_provider_failure(u, db_session, "AI_PROVIDER_UNAVAILABLE", no_signal_routes=3)) is True
    finally:
        hr.RETRY_STATE.reset(tok)
    assert state["defer"] is True and state["no_signal_routes"] == 3


def test_a_verdict_sent_marker_reschedules_as_a_normal_retry_never_abandoned(db_session):
    job = q.enqueue(db_session, update_id=31, chat_id=5, telegram_user_id=9, update_json={"update_id": 31}, now=T0)
    (claimed,) = q.claim_due(db_session, now=T0 + timedelta(seconds=61))
    assert q.reschedule(db_session, claimed.id, hr.VERDICT_SENT, now=T0 + timedelta(seconds=70)) == q.QUEUED
    db_session.expire_all()
    j = db_session.get(AiRetryJob, job.id)
    assert j.status == q.QUEUED and j.last_error_code == hr.VERDICT_SENT


# ---- malformed-on-every-route: one background retry, then the plain verdict (not a provider outage) ----

def test_every_route_malformed_returns_malformed_output_not_provider_failure(monkeypatch):
    _setup(monkeypatch, [MALFORMED, MALFORMED, MALFORMED, MALFORMED])
    assert _run_vision() == {"__error_code__": "malformed_output"}


def test_malformed_plus_a_503_stays_a_provider_failure(monkeypatch):
    _setup(monkeypatch, [MALFORMED, DOWN503, MALFORMED, DOWN503])
    assert _run_vision().get("__error_code__") != "malformed_output"


def test_malformed_plus_a_declared_missing_field_is_not_the_malformed_class(monkeypatch):
    _setup(monkeypatch, [MALFORMED, MISSING])
    assert _run_vision().get("__error_code__") != "malformed_output"


def test_routing_maps_malformed_output_to_non_signal_for_text_and_image():
    from capitalguard.application.services import historical_ai_routing as hr_

    async def img():
        return {"status": "error", "error_code": "malformed_output"}

    d = asyncio.run(hr_.route_image(img, retry_delay=0))
    assert (d.outcome, d.stage, d.failure_class) == (hr_.NON_SIGNAL, False, "AI_MALFORMED_OUTPUT")

    from tests.test_historical_ai_routing import PARSER, NOISE
    reply = {"status": "error", "error_code": "malformed_output"}

    async def call(text):
        return reply

    loc = PARSER.parse(NOISE)
    for fn in (lambda: hr_.route_text(loc, NOISE, call), lambda: hr_.route_text_ai_first(loc, NOISE, call)):
        d = asyncio.run(fn())
        assert (d.outcome, d.stage, d.failure_class) == (hr_.NON_SIGNAL, False, "AI_MALFORMED_OUTPUT")


def test_malformed_output_gets_exactly_one_retry_then_the_plain_verdict(db_session):
    u = SimpleNamespace(update_id=71, message=SimpleNamespace(chat_id=5, message_id=11, sent=[]), effective_user=SimpleNamespace(id=9),
                        to_dict=lambda: {"update_id": 71, "message": {"text": "x"}})

    async def _reply(t, **k):
        u.message.sent.append(t)
    u.message.reply_text = _reply
    assert asyncio.run(hr.defer_empty_read(u, db_session)) is True            # first sight: queued
    tok = hr.RETRY_STATE.set({"attempts": 2, "job_id": None})
    try:
        assert asyncio.run(hr.defer_empty_read(u, db_session)) is False        # on the retry: plain verdict
    finally:
        hr.RETRY_STATE.reset(tok)
