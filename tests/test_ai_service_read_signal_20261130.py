import asyncio
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / "ai_service"))
import main as ai_main  # noqa: E402
from services import single_truth_reader as R  # noqa: E402
from fastapi import HTTPException  # noqa: E402


class Req:
    def __init__(self, body):
        self._b = body

    async def json(self):
        if isinstance(self._b, Exception):
            raise self._b
        return self._b


def call(body):
    return asyncio.run(ai_main.read_signal(Req(body)))


def test_endpoint_is_off_by_default(monkeypatch):
    monkeypatch.delenv("SINGLE_TRUTH_READER_ENABLED", raising=False)
    with pytest.raises(HTTPException) as e:
        call({"text": "x" * 10})
    assert e.value.status_code == 404


def test_endpoint_validates_input_and_returns_the_model_object_untouched(monkeypatch):
    monkeypatch.setenv("SINGLE_TRUTH_READER_ENABLED", "1")
    for bad in ({"text": ""}, {"text": "x" * 6001}, ValueError("bad json")):
        with pytest.raises(HTTPException) as e:
            call(bad)
        assert e.value.status_code == 400
    seen = {}

    async def fake(text, feedback=None):
        seen.update(text=text, feedback=feedback)
        return {"status": "ok", "reply": {"message_kind": "SIGNAL"}}
    monkeypatch.setattr(R, "read_once", fake)
    assert call({"text": "hello there", "feedback": "f"}) == {"status": "ok", "reply": {"message_kind": "SIGNAL"}}
    assert seen == {"text": "hello there", "feedback": "f"}


def test_payload_is_deterministic_and_carries_the_rules_and_feedback():
    p = R.build_payload("MSG", "re-ask note", "m")
    assert p["temperature"] == 0.0 and p["response_format"] == {"type": "json_object"}
    assert [m["role"] for m in p["messages"]] == ["system", "user", "user"] and p["messages"][2]["content"] == "re-ask note"
    sysmsg = p["messages"][0]["content"]
    for must in ("Never invent", "LABELS, not prices", "price_to", "STATED", "evidence"):
        assert must in sysmsg
    assert len(R.build_payload("MSG", None, "m")["messages"]) == 2


def test_prompt_example_is_valid_for_the_checker():
    from capitalguard.application.services import single_truth_extraction as S
    ex = R.SYSTEM_PROMPT_SINGLE_TRUTH.split("Return exactly this JSON and nothing else:")[1]
    S.parse_reading(json.loads(ex))


class _Route:
    protocol, model, api_url, route_name, timeout, extra_body = "openai", "m", "http://x", "r1", 5, {}

    def headers(self):
        return {}


class _Router:
    def __init__(self, routes):
        self._r, self.ok, self.bad = routes, 0, 0

    def routes_for(self, kind):
        return self._r

    def record_success(self, r):
        self.ok += 1

    def record_failure(self, r, s, retry_after=None):  # plan 3.4: quota hint reaches the router
        self.bad += 1


def _run_once(monkeypatch, routes, results):
    monkeypatch.setenv("SINGLE_TRUTH_READER_ENABLED", "1")
    monkeypatch.setenv("AI_ROUTER_ENABLED", "1")
    router = _Router(routes)
    monkeypatch.setattr(R, "get_provider_router", lambda: router)
    it = iter(results)

    async def post(url, headers, payload):
        return next(it)
    monkeypatch.setattr(R, "_post_with_retries", post)
    monkeypatch.setattr(R, "extract_text_response", lambda body: body)
    return asyncio.run(R.read_once("hello world", None)), router


def test_read_once_outcomes(monkeypatch):
    out, router = _run_once(monkeypatch, [_Route()], [(True, '{"message_kind": "SIGNAL"}', 200, None, None, None)])
    assert out["status"] == "ok" and out["reply"] == {"message_kind": "SIGNAL"} and router.ok == 1
    out, router = _run_once(monkeypatch, [_Route()], [(False, None, 503, None, None, None)])
    assert out == {"status": "provider_error", "provider_usage": {'provider_calls': 0, 'prompt_tokens': 0, 'completion_tokens': 0, 'total_tokens': 0, 'cost': 0.0, 'currency': None, 'usage_complete': True, 'cost_complete': True, 'unavailable_reason': None}} and router.bad == 1
    out, _ = _run_once(monkeypatch, [_Route()], [(True, "not json at all", 200, None, None, None)])
    assert out == {"status": "malformed", "provider_usage": {'provider_calls': 0, 'prompt_tokens': 0, 'completion_tokens': 0, 'total_tokens': 0, 'cost': 0.0, 'currency': None, 'usage_complete': True, 'cost_complete': True, 'unavailable_reason': None}}
    out, _ = _run_once(monkeypatch, [_Route()], [(True, "[1, 2]", 200, None, None, None)])
    assert out == {"status": "malformed", "provider_usage": {'provider_calls': 0, 'prompt_tokens': 0, 'completion_tokens': 0, 'total_tokens': 0, 'cost': 0.0, 'currency': None, 'usage_complete': True, 'cost_complete': True, 'unavailable_reason': None}}
    out, _ = _run_once(monkeypatch, [], [])
    assert out == {"status": "provider_error", "provider_usage": {'provider_calls': 0, 'prompt_tokens': 0, 'completion_tokens': 0, 'total_tokens': 0, 'cost': 0.0, 'currency': None, 'usage_complete': True, 'cost_complete': True, 'unavailable_reason': None}}
    out, _ = _run_once(monkeypatch, [_Route(), _Route()], [(False, None, 429, None, None, None), (True, '{"a": 1}', 200, None, None, None)])
    assert out["status"] == "ok"


def test_prompt_teaches_target_share_pct_and_distinguishes_move_percent():
    p = R.SYSTEM_PROMPT_SINGLE_TRUTH
    assert "share of the position for a target" in p
    assert "MOVE" in p and "never a pct" in p          # (4.0%) beside a target price is not the allocation
    assert "omit pct" in p
