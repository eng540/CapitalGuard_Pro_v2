import asyncio
from decimal import Decimal

import pytest

from capitalguard.application.services import historical_ai_routing as r
from capitalguard.application.services.historical_parser_service import HistoricalParseResult, HistoricalParserService
from capitalguard.application.services.parsing_service import ParsingService
from capitalguard.infrastructure.db.repository import ParsingRepository

PARSER = HistoricalParserService(ParsingService(ParsingRepository))
SIGNAL = "BTCUSDT LONG\nEntry: 100\nSL: 90\nTP1: 110\nTP2: 120"
PARTIAL = "BTC long entry 100 sl 90"
NOISE = "TEST ONLY: CG Test Lab private channel verification message. Not a signal."
NO_SIGNAL_REPLY = {"status": "error", "error": "x", "parser_path_used": "failed"}  # ai-service contract: explicit no-signal
GOOD = {"status": "success", "data": {"asset": "ETHUSDT", "side": "LONG", "entry": 100, "stop_loss": 90, "targets": [{"price": 110, "close_percent": 50}, {"price": 120, "close_percent": 50}]}}


class Spy:
    def __init__(self, reply=None, exc=None):
        self.calls, self.reply, self.exc = 0, reply, exc

    async def __call__(self, text):
        self.calls += 1
        if self.exc:
            raise self.exc
        return self.reply


def go(text, ai):
    return asyncio.run(r.route_text_ai_first(PARSER.parse(text), text, ai))


def test_unparsed_text_goes_to_ai_and_a_valid_reply_is_staged_as_ai_parsed():
    s = Spy(GOOD)
    d = go("ETH long, in at one hundred, stop ninety, targets 110 and 120", s)
    assert s.calls == 1 and d.outcome == r.AI_PARSED and d.stage and d.parse_status == "PARSED" and d.parser_path == "ai_service"
    assert d.data["asset"] == "ETHUSDT" and d.data["entry"] == Decimal("100") and len(d.data["targets"]) == 2


def test_non_signal_is_rejected_and_not_staged_when_ai_says_no_signal():
    d = go(NOISE, Spy(NO_SIGNAL_REPLY))
    assert (d.outcome, d.stage) == (r.NON_SIGNAL, False)


def test_ai_not_configured_is_a_provider_failure_never_a_silent_non_signal():
    d = go(NOISE, None)
    assert (d.outcome, d.stage, d.failure_class) == (r.PROVIDER_FAILURE, False, "AI_NOT_CONFIGURED")


@pytest.mark.parametrize("exc", [r.AiProviderError("transport"), r.AiProviderError("http_error"), r.AiProviderError("bad_json")])
def test_provider_failure_on_unparsed_is_its_own_outcome_not_non_signal(exc):
    d = go(NOISE, Spy(exc=exc))
    assert (d.outcome, d.stage) == (r.PROVIDER_FAILURE, False) and d.failure_class == "AiProviderError"


@pytest.mark.parametrize("bad", [
    # A missing/conflicting direction is a kept partial since plan 3.4 v2;
    # a stated but unusable target price remains unusable whole.
    {"status": "success", "data": {"asset": "X", "side": "LONG", "entry": 1, "stop_loss": 0.5, "targets": [{"price": "abc"}]}},
    {"status": "success", "data": {"asset": "X", "side": "LONG", "entry": "NaN", "stop_loss": 1, "targets": [{"price": 2}]}},
    ["not a dict"],
])
def test_unusable_ai_data_is_a_provider_failure_never_staged(bad):
    d = go(NOISE, Spy(bad))
    assert (d.outcome, d.stage) == (r.PROVIDER_FAILURE, False)


@pytest.mark.parametrize("partial", [
    {"status": "success", "data": {"asset": "X", "side": "LONG", "entry": 1, "stop_loss": 0.5, "targets": []}},
])
def test_partial_ai_data_is_staged_partial_not_rejected_whole(partial):
    # Root cause 2026-12-21: a missing element voided the whole reading.
    d = go(NOISE, Spy(partial))
    assert (d.outcome, d.stage, d.parse_status) == (r.AI_PARSED, True, "PARTIAL")


def test_partial_local_is_completed_by_a_valid_ai_reply():
    d = go(PARTIAL, Spy(GOOD))
    assert d.outcome == r.AI_PARSED and d.parse_status == "PARSED"


def test_http_caller_maps_failures_to_provider_error_without_provider_text(monkeypatch):
    import httpx

    class Resp:
        def __init__(self, code, body, bad=False):
            self.status_code, self._b, self._bad = code, body, bad

        def json(self):
            if self._bad:
                raise ValueError("SECRET-PROVIDER-TEXT")
            return self._b

    def client(resp=None, exc=None):
        class C:
            async def __aenter__(s): return s
            async def __aexit__(s, *a): return False
            async def post(s, *a, **k):
                if exc: raise exc
                return resp
        return C

    for kw in ({"exc": httpx.ConnectError("SECRET-PROVIDER-TEXT")}, {"resp": Resp(500, {})}, {"resp": Resp(200, None, bad=True)}, {"resp": Resp(200, [1])}):
        monkeypatch.setattr(httpx, "AsyncClient", client(**kw))
        with pytest.raises(r.AiProviderError) as e:
            asyncio.run(r.make_http_ai_call("http://x/ai/parse", 1)("t"))
        assert "SECRET" not in repr(e.value) and e.value.__cause__ is None
    monkeypatch.setattr(httpx, "AsyncClient", client(resp=Resp(200, GOOD)))
    assert asyncio.run(r.make_http_ai_call("http://x/ai/parse", 1)("t")) == GOOD


EXACT_OBSERVED = "TEST ONLY: CG Test Lab private channel verification message. Not a signal."


def test_exact_observed_verification_text_is_unparsed_by_the_real_parser_and_rejected():
    assert PARSER.parse(EXACT_OBSERVED).parse_status == "UNPARSED"
    for ai in (None, Spy(NO_SIGNAL_REPLY), Spy(exc=r.AiProviderError("transport"))):
        d = go(EXACT_OBSERVED, ai)
        assert d.stage is False and d.outcome in (r.NON_SIGNAL, r.PROVIDER_FAILURE)


def test_asset_and_side_words_without_any_price_field_are_not_staged():
    text = EXACT_OBSERVED + " LONG"
    local = PARSER.parse(text)
    assert local.parse_status == "PARTIAL" and local.data["asset"] == "TEST" and local.data["side"] == "LONG"
    assert go(text, None).outcome == r.PROVIDER_FAILURE  # no AI configured: a failure, never a silent verdict
    assert go(text, Spy(NO_SIGNAL_REPLY)).outcome == r.NON_SIGNAL


def test_http_200_error_with_validation_error_code_is_a_provider_failure_but_plain_error_is_no_signal():
    for code in ("validation_error", "provider_unavailable", "provider_rate_limited"):
        d = go(NOISE, Spy({"status": "error", "error": "x", "error_code": code}))
        assert (d.outcome, d.stage) == (r.PROVIDER_FAILURE, False), code
    d = go(NOISE, Spy(NO_SIGNAL_REPLY))
    assert (d.outcome, d.stage) == (r.NON_SIGNAL, False)


def test_overall_deadline_bounds_a_slow_drip_call_and_is_a_provider_failure():
    async def slow(text):
        while True:  # keeps "making progress" forever, as a slow-drip body would
            await asyncio.sleep(0.01)

    async def main():
        t0 = asyncio.get_event_loop().time()
        d = await r.route_text_ai_first(PARSER.parse(NOISE), NOISE, slow, deadline_seconds=0.1)
        return d, asyncio.get_event_loop().time() - t0

    d, elapsed = asyncio.run(asyncio.wait_for(main(), 5))  # outer bound: a broken deadline fails instead of hanging CI
    assert (d.outcome, d.stage, d.failure_class) == (r.PROVIDER_FAILURE, False, "AI_DEADLINE") and elapsed < 1.0


def test_cancellation_is_not_swallowed_by_the_router():
    started = asyncio.Event()

    async def hang(text):
        started.set()
        await asyncio.sleep(60)

    async def main():
        task = asyncio.ensure_future(r.route_text_ai_first(PARSER.parse(NOISE), NOISE, hang))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(main())


def _img(reply=None, exc=None):
    async def call():
        if exc:
            raise exc
        return reply
    return call


@pytest.mark.parametrize("reply,outcome", [
    (IMG := {"status": "success", "data": {"asset": "ETHUSDT", "entry": "1"}}, r.AI_PARSED),
    ({"status": "success", "data": {}}, r.NON_SIGNAL),
    ({"status": "success", "data": None}, r.NON_SIGNAL),
    ({"status": "error", "error": "no signal", "parser_path_used": "failed"}, r.NON_SIGNAL),
    ({"status": "error", "error_code": "ai_unreachable"}, r.PROVIDER_FAILURE),
    ({"status": "error", "error_code": "telegram_file_unavailable"}, r.PROVIDER_FAILURE),
    ({"status": "error", "error_code": "ai_http_error"}, r.PROVIDER_FAILURE),
    ({"status": "error", "error_code": "validation_error"}, r.PROVIDER_FAILURE),
    ({"status": "error", "error_code": "provider_rate_limited"}, r.PROVIDER_FAILURE),
    ("junk", r.PROVIDER_FAILURE),
])
def test_image_reply_classification(reply, outcome):
    d = asyncio.run(r.route_image(_img(reply), retry_delay=0))
    assert d.outcome == outcome and d.stage == (outcome == r.AI_PARSED)


def test_image_deadline_and_cancellation():
    async def slow():
        while True:
            await asyncio.sleep(0.01)

    d = asyncio.run(asyncio.wait_for(r.route_image(slow, deadline_seconds=0.1), 5))
    assert (d.outcome, d.failure_class) == (r.PROVIDER_FAILURE, "AI_DEADLINE")

    async def main():
        t = asyncio.ensure_future(r.route_image(slow))
        await asyncio.sleep(0.05)
        t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t

    asyncio.run(main())


def test_image_exception_is_a_provider_failure_with_type_only():
    d = asyncio.run(r.route_image(_img(exc=RuntimeError("SECRET-TOKEN-IN-URL"))))
    assert d.outcome == r.PROVIDER_FAILURE and d.failure_class == "RuntimeError" and "SECRET" not in repr(d)


def test_unlabeled_price_text_is_rejected_unless_the_ai_rescues_it_deliberate_product_choice():
    text = "BTC long 100"
    local = PARSER.parse(text)
    assert local.parse_status == "PARTIAL" and local.data["entry"] is None  # no label, so no entry/stop/target field
    assert go(text, None).outcome == r.PROVIDER_FAILURE
    assert go(text, Spy(NO_SIGNAL_REPLY)).outcome == r.NON_SIGNAL
    assert go(text, Spy(GOOD)).outcome == r.AI_PARSED


def test_llm_unexpected_error_code_is_a_provider_failure():
    d = go(NOISE, Spy({"status": "error", "error_code": "llm_unexpected"}))
    assert (d.outcome, d.stage) == (r.PROVIDER_FAILURE, False)


def _counting(replies):
    calls = []

    async def call():
        calls.append(1)
        return replies[min(len(calls), len(replies)) - 1]

    return call, calls


_OK = {"status": "success", "data": {"asset": "BTCUSDT", "side": "LONG", "entry": 1, "stop_loss": 0.5, "targets": [2]}}


def test_image_busy_provider_is_retried_once_then_succeeds():
    call, calls = _counting([{"status": "error", "error_code": "provider_unavailable"}, _OK])
    d = asyncio.run(r.route_image(call, retry_delay=0))
    assert d.outcome == r.AI_PARSED and len(calls) == 2


def test_image_busy_twice_is_a_provider_failure_after_exactly_two_calls():
    call, calls = _counting([{"status": "error", "error_code": "provider_rate_limited"}])
    d = asyncio.run(r.route_image(call, retry_delay=0))
    assert (d.outcome, d.failure_class, len(calls)) == (r.PROVIDER_FAILURE, "AI_PROVIDER_RATE_LIMITED", 2)


@pytest.mark.parametrize("reply", [{"status": "error", "error_code": "ai_unreachable"}, {"status": "error", "error": "no signal"}, _OK])
def test_image_other_outcomes_are_not_retried(reply):
    call, calls = _counting([reply])
    asyncio.run(r.route_image(call, retry_delay=0))
    assert len(calls) == 1


def test_reject_reply_names_the_real_cause():
    from capitalguard.interfaces.telegram import historical_forwarding_handler as h

    class M:
        message_id = 11

        def __init__(self):
            self.t = None

        async def reply_text(self, t, **k):
            self.t = t

    def run(*a, **k):
        m = M()
        asyncio.run(h._reject_unstaged(m, *a, **k))
        return m.t

    busy = run(r.PROVIDER_FAILURE, "AI_PROVIDER_UNAVAILABLE")
    assert "مشغولة" in busy and "غير متاحة" not in busy and "لم يُحفظ شيء" in busy
    assert "غير متاحة" in run(r.PROVIDER_FAILURE, "AI_AI_UNREACHABLE")
    assert "لا تحتوي توصية" in run(r.NON_SIGNAL, "AI_NO_SIGNAL")
    assert "نص الرسالة لا يحتوي توصية" in run(r.PROVIDER_FAILURE, "AI_PROVIDER_UNAVAILABLE", text_not_signal=True)
    assert "نص الرسالة لا يحتوي توصية" not in run(r.PROVIDER_FAILURE, "AI_PROVIDER_UNAVAILABLE")


def test_image_retry_deadline_accounts_for_time_already_spent():
    calls = []

    async def slow_busy():
        calls.append(1)
        await asyncio.sleep(0.3)
        return {"status": "error", "error_code": "provider_unavailable"}

    # overall deadline 5.5 s, first call spends 0.3 s, retry_delay 0.1: remaining 5.1 > 5 -> retries
    d = asyncio.run(r.route_image(slow_busy, deadline_seconds=5.5, retry_delay=0.1))
    assert len(calls) == 2 and d.failure_class == "AI_PROVIDER_UNAVAILABLE"
    # deadline 5.3 s: after 0.3 s spent and 0.1 s delay only 4.9 s remain -> no retry
    calls.clear()
    asyncio.run(r.route_image(slow_busy, deadline_seconds=5.3, retry_delay=0.1))
    assert len(calls) == 1


def test_logic_conflict_in_the_reading_is_kept_and_named_never_voided():
    # D28b (owner 63130801): stop above a long entry travels as a named flag; the reading is not a provider failure.
    bad = {"status": "success", "data": {"asset": "X", "side": "LONG", "entry": 100, "stop_loss": 110, "targets": [{"price": 120}]}}
    d = go(NOISE, Spy(bad))
    assert (d.outcome, d.stage) == (r.AI_PARSED, True)
    assert "LONG_STOP_MUST_BE_BELOW_ENTRY" in d.data.get("review_flags", []) and d.data.get("needs_review") is True
