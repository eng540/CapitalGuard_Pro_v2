"""ImageParsingService must not log or return the bot token (it is part of the Telegram file URL) or provider text."""
import asyncio
import logging

import httpx

from capitalguard.application.services import image_parsing_service as ips

TOKEN = "123456:SECRET-BOT-TOKEN-VALUE"


def _svc(monkeypatch, handler):
    monkeypatch.setattr(ips, "BOT_TOKEN", TOKEN)
    monkeypatch.setattr(ips, "TELEGRAM_API_BASE", f"https://api.telegram.org/bot{TOKEN}")
    monkeypatch.setattr(ips, "AI_SERVICE_URL", "http://ai.invalid/ai/parse")
    s = ips.ImageParsingService()
    s.http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return s


def _run(s):
    return asyncio.run(s.parse_image_from_file_id(1, "FILE"))


def test_telegram_http_status_error_does_not_leak_the_token_and_is_a_coded_failure(monkeypatch, caplog):
    def handler(request):
        return httpx.Response(401, request=request)

    caplog.set_level(logging.DEBUG)
    out = _run(_svc(monkeypatch, handler))
    assert out["status"] == "error" and out["error_code"] == "telegram_file_unavailable"
    assert "SECRET-BOT-TOKEN" not in caplog.text and "SECRET-BOT-TOKEN" not in repr(out)


def test_ai_http_error_returns_a_coded_failure_without_provider_detail(monkeypatch, caplog):
    def handler(request):
        if "getFile" in request.url.path:
            return httpx.Response(200, json={"ok": True, "result": {"file_path": "p/x.jpg"}})
        return httpx.Response(503, json={"detail": "PROVIDER-INTERNAL-DETAIL"})

    caplog.set_level(logging.DEBUG)
    out = _run(_svc(monkeypatch, handler))
    assert out["error_code"] == "provider_unavailable" and "PROVIDER-INTERNAL" not in repr(out) and "PROVIDER-INTERNAL" not in caplog.text
    assert "SECRET-BOT-TOKEN" not in caplog.text


import pytest  # noqa: E402


@pytest.mark.parametrize("status,code", [(429, "provider_rate_limited"), (503, "provider_unavailable"), (500, "provider_unavailable"), (502, "provider_unavailable"), (504, "provider_unavailable"), (408, "provider_unavailable"), (400, "ai_http_error"), (401, "ai_http_error"), (404, "ai_http_error"), (422, "ai_http_error")])
def test_ai_service_status_keeps_the_busy_cause_and_nothing_else(monkeypatch, caplog, status, code):
    def handler(request):
        if "getFile" in request.url.path:
            return httpx.Response(200, json={"ok": True, "result": {"file_path": "p/x.jpg"}})
        return httpx.Response(status, json={"detail": "PROVIDER-INTERNAL-DETAIL"})

    caplog.set_level(logging.DEBUG)
    out = _run(_svc(monkeypatch, handler))
    assert out["error_code"] == code and "PROVIDER-INTERNAL" not in repr(out) and "PROVIDER-INTERNAL" not in caplog.text


def test_ai_unreachable_is_coded_and_logs_type_only(monkeypatch, caplog):
    def handler(request):
        if "getFile" in request.url.path:
            return httpx.Response(200, json={"ok": True, "result": {"file_path": "p/x.jpg"}})
        raise httpx.ConnectError("boom SECRET-BOT-TOKEN")

    caplog.set_level(logging.DEBUG)
    out = _run(_svc(monkeypatch, handler))
    assert out["error_code"] == "ai_unreachable" and "SECRET-BOT-TOKEN" not in caplog.text
