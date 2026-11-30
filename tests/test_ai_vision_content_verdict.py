"""Vision path: a model verdict on the image is content, not provider failure (offline, fakes only).

Mirrors the text-path rule (F-29). Mixed results (one route answered, another failed) stay unavailable.
"""
import asyncio
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ai_service"))

from services import image_parser, parsing_manager  # noqa: E402
from services.provider_router import ProviderRoute, ProviderRouter  # noqa: E402
import tests.test_vision_route_same_url_failover as v  # noqa: E402

URL = "https://integrate.api.nvidia.com/v1/chat/completions"


def _body(obj):
    return {"choices": [{"message": {"content": json.dumps(obj)}}]}


def _setup(monkeypatch, replies):
    routes = tuple(ProviderRoute("nvidia", f"m{i}", URL, "k-test", "openai", frozenset({"vision"}), 10 * (i + 1), f"r{i}")
                   for i in range(len(replies)))
    router = ProviderRouter(routes)
    calls = []

    async def post(url, headers, payload):
        i = int(payload["model"][1:])
        calls.append(i)
        return replies[i]

    monkeypatch.setattr(image_parser, "get_provider_router", lambda: router)
    monkeypatch.setattr(image_parser, "router_enabled", lambda: True)
    monkeypatch.setattr(image_parser, "_post_with_retries", post)
    monkeypatch.setattr(image_parser.httpx, "AsyncClient", lambda *a, **k: v._Client())
    return calls


def _run():
    return asyncio.run(image_parser.parse_with_vision("https://example.invalid/synthetic.png"))


MISSING = (True, _body({"error": "Missing required fields."}), 200, "")
INVALID = (True, _body({"error": "Financial validation failed (e.g., SL vs Entry)."}), 200, "")
DOWN = (False, None, 503, "")
EMPTY = (True, {"choices": [{"message": {"content": ""}}]}, 200, "")
GOOD = (True, _body({"asset": "ETHUSDT", "side": "LONG", "entry": "100", "stop_loss": "90",
                     "targets": [{"price": "110", "close_percent": 100}]}), 200, "")


def test_all_routes_answer_missing_fields_is_no_signal(monkeypatch):
    calls = _setup(monkeypatch, [MISSING, MISSING])
    assert _run() == {"__error_code__": "no_signal"}
    assert calls == [0, 1]


def test_a_model_declared_invalid_numbers_is_invalid_signal_not_no_signal(monkeypatch):
    _setup(monkeypatch, [INVALID, MISSING])
    assert _run() == {"__error_code__": "invalid_signal"}


def test_mixed_answer_and_provider_failure_stays_unavailable(monkeypatch):
    _setup(monkeypatch, [INVALID, DOWN])
    assert _run() == {"__error_code__": "provider_unavailable"}
    _setup(monkeypatch, [DOWN, MISSING])
    assert _run() == {"__error_code__": "provider_unavailable"}


def test_all_routes_down_stays_unavailable(monkeypatch):
    _setup(monkeypatch, [DOWN, DOWN])
    assert _run() == {"__error_code__": "provider_unavailable"}


def test_empty_body_is_a_provider_side_failure(monkeypatch):
    _setup(monkeypatch, [MISSING, EMPTY])
    assert _run() == {"__error_code__": "provider_unavailable"}


def test_rate_limit_still_wins(monkeypatch):
    _setup(monkeypatch, [MISSING, (False, None, 429, "")])
    assert _run() == {"__error_code__": "provider_rate_limited"}


def test_valid_signal_still_succeeds_after_a_no_signal_route(monkeypatch):
    _setup(monkeypatch, [MISSING, GOOD])
    result = _run()
    assert result["asset"] == "ETHUSDT" and str(result["entry"]) == "100"


def test_manager_surfaces_the_honest_message_and_code(monkeypatch):
    _setup(monkeypatch, [MISSING, MISSING])
    out = asyncio.run(parsing_manager.ParsingManager(1, image_url="https://example.invalid/s.png").analyze_image())
    assert out["status"] == "error" and out["error_code"] == "no_signal"
    assert "unavailable" not in out["error"]


# --- circuit health: content verdicts credit the route like the text path; provider failures still open it ---

def _routes_for(monkeypatch, replies):
    _setup(monkeypatch, replies)
    return image_parser.get_provider_router()


def test_repeated_no_signal_images_never_open_the_circuit(monkeypatch):
    router = _routes_for(monkeypatch, [MISSING, MISSING])
    for _ in range(6):
        assert _run() == {"__error_code__": "no_signal"}
    assert router._circuits == {}
    assert [r.name for r in router.routes_for("vision")] == ["r0", "r1"]


def test_repeated_invalid_numbers_do_not_open_the_circuit(monkeypatch):
    router = _routes_for(monkeypatch, [INVALID, INVALID])
    for _ in range(6):
        assert _run() == {"__error_code__": "invalid_signal"}
    assert router._circuits == {}


def test_provider_failures_still_open_the_circuit(monkeypatch):
    router = _routes_for(monkeypatch, [DOWN, DOWN])
    for _ in range(4):
        _run()
    assert [r.name for r in router.routes_for("vision")] == []


def test_a_postprocess_exception_is_not_credited_as_healthy(monkeypatch):
    bad = (True, _body({"asset": "ETHUSDT", "side": "LONG", "entry": "x1", "stop_loss": "90", "targets": 5}), 200, "")
    router = _routes_for(monkeypatch, [bad, bad])
    seen = []
    real = router.record_success
    monkeypatch.setattr(router, "record_success", lambda route: (seen.append(route.name), real(route)))
    _run()
    # entry parse failure is a content verdict (credited); an exception inside post-processing is not
    monkeypatch.setattr(image_parser, "normalize_targets", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    seen.clear()
    _setup(monkeypatch, [GOOD, GOOD])
    r2 = image_parser.get_provider_router()
    monkeypatch.setattr(r2, "record_success", lambda route: seen.append(route.name))
    assert _run() == {"__error_code__": "provider_unavailable"}
    assert seen == []


# --- logs: model output and exception text never reach the log (negative control with a marker) ---

SECRET = "SECRETMARK-9f3a"


def test_model_declared_error_text_is_not_logged(monkeypatch, caplog):
    import logging
    caplog.set_level(logging.DEBUG)
    reply = (True, _body({"error": f"Missing required fields {SECRET}"}), 200, "")
    _setup(monkeypatch, [reply, reply])
    assert _run() == {"__error_code__": "no_signal"}
    assert SECRET not in caplog.text


def test_exception_and_undecodable_model_text_are_not_logged(monkeypatch, caplog):
    import logging
    caplog.set_level(logging.DEBUG)
    garbled = (True, {"choices": [{"message": {"content": "{" + SECRET + " not json"}}]}, 200, "")
    _setup(monkeypatch, [garbled, garbled])
    _run()
    assert SECRET not in caplog.text
    monkeypatch.setattr(image_parser, "normalize_targets", lambda *a, **k: (_ for _ in ()).throw(RuntimeError(SECRET)))
    _setup(monkeypatch, [GOOD, GOOD])
    _run()
    assert SECRET not in caplog.text


def test_content_answer_resets_earlier_transient_failure_count(monkeypatch):
    """A 200 content verdict must credit the route (clear its failure streak), like the text path."""
    router = _routes_for(monkeypatch, [MISSING, MISSING])
    for r in router.routes_for("vision"):
        router.record_failure(r, 503)
        assert router._circuits[r.route_name].failures == 1
    assert _run() == {"__error_code__": "no_signal"}
    assert router._circuits == {}


TOKEN = "123456789:AAFAKETOKENFAKETOKENFAKETOKEN12345"
DSN = "postgresql://user:pw-SECRETPW@db.internal:5432/app"


def test_no_token_dsn_url_or_model_text_reaches_any_log_across_paths(monkeypatch, caplog):
    import logging
    caplog.set_level(logging.DEBUG)
    leaky = f"model saw {TOKEN} and {DSN}"
    boom = RuntimeError(f"{DSN} {TOKEN}")
    variants = [
        (True, _body({"error": leaky}), 200, ""),
        (True, _body({"asset": "X", "side": "LONG", "entry": leaky, "stop_loss": "9", "targets": [1]}), 200, ""),
        (True, _body([{"note": leaky}]), 200, ""),
        (True, {"choices": [{"message": {"content": "{" + leaky}}]}, 200, ""),
        (True, _body(leaky), 200, ""),
    ]
    for reply in variants:
        _setup(monkeypatch, [reply, reply])
        asyncio.run(image_parser.parse_with_vision(f"https://api.telegram.org/file/bot{TOKEN}/photos/a.jpg?token={TOKEN}"))
    monkeypatch.setattr(image_parser, "normalize_targets", lambda *a, **k: (_ for _ in ()).throw(boom))
    _setup(monkeypatch, [GOOD, GOOD])
    asyncio.run(image_parser.parse_with_vision(f"https://api.telegram.org/file/bot{TOKEN}/photos/a.jpg"))
    text = caplog.text
    for needle in (TOKEN, "AAFAKETOKEN", "SECRETPW", "db.internal", "model saw"):
        assert needle not in text, needle
    assert "Traceback" not in text


def test_truncated_json_is_explicitly_no_signal_not_invalid(monkeypatch):
    """Documented semantics: undecodable 2xx model text is a content verdict (no_signal), never invalid_signal."""
    garbled = (True, {"choices": [{"message": {"content": '{"asset": "ETHUSDT", "side"'}}]}, 200, "")
    _setup(monkeypatch, [garbled, garbled])
    assert _run() == {"__error_code__": "no_signal"}


def test_extractor_exception_and_json_decode_errors_carry_no_text(monkeypatch, caplog):
    import logging
    caplog.set_level(logging.DEBUG)
    leaky = f"{TOKEN} {DSN}"
    # extractor raises with private text in its message
    _setup(monkeypatch, [GOOD, GOOD])
    monkeypatch.setattr(image_parser, "extract_text_response", lambda *a, **k: (_ for _ in ()).throw(ValueError(leaky)))
    assert _run() == {"__error_code__": "provider_unavailable"}  # extractor failure is provider-side
    # outer-JSON block found but json.loads rejects it, with private text in the message
    _setup(monkeypatch, [GOOD, GOOD])
    monkeypatch.setattr(image_parser, "extract_text_response", lambda *a, **k: '{"a": 1}')
    monkeypatch.setattr(image_parser.json, "loads", lambda *a, **k: (_ for _ in ()).throw(ValueError(leaky)))
    _run()
    for needle in (TOKEN, "SECRETPW", "db.internal"):
        assert needle not in caplog.text, needle


KEYMARK = "KEYMARK-7c1e"


def _legacy_openrouter(monkeypatch, primary, google_reply):
    """Legacy (router off) openrouter primary + google direct fallback, config URLs carrying credential markers."""
    primary_url = f"https://user:{KEYMARK}@openrouter.example/v1/chat?api_key={KEYMARK}#{KEYMARK}"
    google_url = f"https://google.example/v1beta/models/gemini-x:generateContent?key={KEYMARK}"
    monkeypatch.setattr(image_parser, "router_enabled", lambda: False)
    monkeypatch.setattr(image_parser, "LLM_PROVIDER", "openrouter")
    monkeypatch.setattr(image_parser, "LLM_API_KEY", "k-test")
    monkeypatch.setattr(image_parser, "LLM_API_URL", primary_url)
    monkeypatch.setattr(image_parser, "LLM_MODEL", "m-test")
    monkeypatch.setattr(image_parser, "GOOGLE_API_KEY", "g-test")
    monkeypatch.setenv("GOOGLE_API_URL_FALLBACK", google_url)
    monkeypatch.setattr(image_parser.httpx, "AsyncClient", lambda *a, **k: v._Client())

    async def post(url, headers, payload):
        return google_reply if "google.example" in url else primary

    monkeypatch.setattr(image_parser, "_post_with_retries", post)


def test_config_url_credentials_never_reach_telemetry_primary_and_google_fallback(monkeypatch, caplog):
    import logging
    caplog.set_level(logging.DEBUG)
    _legacy_openrouter(monkeypatch, (True, _body({"error": "Missing required fields."}), 200, ""), None)
    _run()
    assert "openrouter.example/v1/chat" in caplog.text  # host + path still logged
    _legacy_openrouter(monkeypatch, DOWN, (True, _body({"error": "Missing required fields."}), 200, ""))
    _run()
    assert "google.example/v1beta/models/gemini-x:generateContent" in caplog.text
    assert KEYMARK not in caplog.text


def test_google_fallback_postprocess_exception_text_is_not_logged(monkeypatch, caplog):
    import logging
    caplog.set_level(logging.DEBUG)
    ok_google = (True, {"candidates": [{"content": {"parts": [{"text": json.dumps({"asset": "ETHUSDT", "side": "LONG",
                 "entry": "100", "stop_loss": "90", "targets": [{"price": "110", "close_percent": 100}]})}]}}]}, 200, "")
    _legacy_openrouter(monkeypatch, DOWN, ok_google)
    monkeypatch.setattr(image_parser, "_extract_google_response", lambda *a, **k: (_ for _ in ()).throw(RuntimeError(f"{DSN} {KEYMARK}")))
    _run()
    assert "google_direct_fallback postprocess error (RuntimeError)" in caplog.text  # the fixed site was reached
    for needle in (KEYMARK, "SECRETPW", "db.internal"):
        assert needle not in caplog.text, needle
