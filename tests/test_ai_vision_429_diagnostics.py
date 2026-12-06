"""Vision 429 diagnostics: the vision rate-limit warning carries the same numbers-and-tokens fields as the
text path, and never a header value, a body, a key or the caption."""
import asyncio
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ai_service"))

from services import image_parser, parsing_utils  # noqa: E402
from services.provider_router import ProviderRoute, ProviderRouter  # noqa: E402
import tests.test_vision_route_same_url_failover as v  # noqa: E402

URL = "https://integrate.api.nvidia.com/v1/chat/completions"


def test_vision_429_warning_carries_diagnostics_and_never_secrets(monkeypatch, caplog):
    caption = "fake caption SECRET-CAPTION-314159"
    route = ProviderRoute("nvidia", "m0", URL, "k-test", "openai", frozenset({"vision"}), 10, "r0")
    router = ProviderRouter((route,))
    monkeypatch.setattr(image_parser, "get_provider_router", lambda: router)
    monkeypatch.setattr(image_parser, "router_enabled", lambda: True)
    monkeypatch.setattr(image_parser.httpx, "AsyncClient", lambda *a, **k: v._Client())

    headers = {
        "Authorization": "Bearer fake-secret-vhdr-555444",
        "Cookie": "session=fake-secret-vhdr-333222",
        "X-Api-Key": "fake-secret-vhdr-111000",
        "Content-Type": "application/json; charset=utf-8",
        "Retry-After": "23",
        "X-RateLimit-Remaining": "0",
        "Server": "cloudflare; ray",
        "CF-RAY": "abc",
    }
    raw = "raw body fake-secret-vbody-998877"
    body = {"error": {"message": f"quota exceeded, please retry. {raw}",
                      "details": [{"@type": "type.googleapis.com/google.rpc.QuotaFailure",
                                   "violations": [{"quotaId": "VisionDay-3"}]}]}}
    diag = parsing_utils._rate_limit_diag(headers, body, raw)

    async def post(url, hdrs, payload):
        return False, body, 429, raw, 23.0, diag

    monkeypatch.setattr(image_parser, "_post_with_retries", post)
    with caplog.at_level(logging.DEBUG):
        out = asyncio.run(image_parser.parse_with_vision("https://example.invalid/synthetic.png", caption=caption))
    assert out == {"__error_code__": "provider_rate_limited"}
    warn = [r for r in caplog.records if r.name == image_parser.log.name and r.levelno >= logging.WARNING]
    assert len(warn) == 1, [r.getMessage() for r in caplog.records]
    msg = warn[0].getMessage()
    assert route.route_name in msg and "VisionDay-3" in msg and "23" in msg
    assert "body_json=True" in msg and "detail_types=google.rpc.QuotaFailure" in msg and "retry_word=True" in msg
    assert f"body_chars={len(raw)}" in msg
    assert "content_type=application/json" in msg
    assert "headers=cf-ray,content-type,retry-after,server,x-ratelimit-remaining" in msg
    assert "rate_headers=retry-after=23,x-ratelimit-remaining=0" in msg
    assert "host_class=proxy" in msg                       # CF-RAY marker wins on a non-google server token
    assert "server=cloudflare##ray" in msg                  # sanitized: ';' and ' ' each replaced by the fixed token
    for r in caplog.records:
        m = r.getMessage()
        for secret in ("fake-secret-vhdr-555444", "fake-secret-vhdr-333222", "fake-secret-vhdr-111000",
                       "fake-secret-vbody-998877", caption):
            assert secret not in m
        assert r.exc_info is None


def _patch_single_route_router(monkeypatch, route, router):
    monkeypatch.setattr(image_parser, "get_provider_router", lambda: router)
    monkeypatch.setattr(image_parser, "router_enabled", lambda: True)
    monkeypatch.setattr(image_parser.httpx, "AsyncClient", lambda *a, **k: v._Client())


def test_vision_429_retry_hint_reaches_record_failure_and_rests_route(monkeypatch):
    """A vision 429 passes the provider's own retry hint to router.record_failure, same as the text
    path: with a 600s hint the route rests per the hint, not merely the fixed client cooldown (45s).
    Resting demotes the route to last place; it never excludes it."""
    import time

    route = ProviderRoute("nvidia", "m0", URL, "k-test", "openai", frozenset({"vision"}), 10, "r0")
    router = ProviderRouter((route,))
    _patch_single_route_router(monkeypatch, route, router)

    async def post(url, hdrs, payload):
        return False, {"error": {"details": []}}, 429, "raw", 600.0, {}

    monkeypatch.setattr(image_parser, "_post_with_retries", post)
    out = asyncio.run(image_parser.parse_with_vision("https://example.invalid/synthetic.png", caption="c"))
    assert out == {"__error_code__": "provider_rate_limited"}
    remaining = router._resting[route.route_name] - time.monotonic()
    assert remaining > 500  # the 600s hint won over the 45s default cooldown


def test_vision_429_without_hint_rests_only_the_default_cooldown(monkeypatch):
    """Control: the same vision 429 with no hint rests the route for the fixed client cooldown only."""
    import time

    route = ProviderRoute("nvidia", "m0", URL, "k-test", "openai", frozenset({"vision"}), 10, "r0")
    router = ProviderRouter((route,))
    _patch_single_route_router(monkeypatch, route, router)

    async def post(url, hdrs, payload):
        return False, {"error": {"details": []}}, 429, "raw", None, {}

    monkeypatch.setattr(image_parser, "_post_with_retries", post)
    out = asyncio.run(image_parser.parse_with_vision("https://example.invalid/synthetic.png", caption="c"))
    assert out == {"__error_code__": "provider_rate_limited"}
    remaining = router._resting[route.route_name] - time.monotonic()
    assert 0 < remaining <= router.rate_limit_cooldown_seconds + 1
