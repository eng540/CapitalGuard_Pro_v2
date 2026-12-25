"""Without AI_SERVICE_URL the image path declares 'unconfigured' in Arabic, never a generic crash.

Regression: __init__ left parse_image_url undefined when unconfigured, so
parse_image_from_file_id raised AttributeError and callers showed a generic error.
"""
import asyncio

from capitalguard.application.services import image_parsing_service as ips


def _unconfigured(monkeypatch):
    # Unconfigured path never uses the HTTP client; isolate construction from local proxy env.
    monkeypatch.setattr(ips.httpx, "AsyncClient", lambda **kw: object())
    monkeypatch.setattr(ips, "AI_SERVICE_URL", None)
    monkeypatch.setattr(ips, "BOT_TOKEN", "test-token")
    return ips.ImageParsingService()


def test_parse_image_unconfigured_declared_arabic(monkeypatch):
    svc = _unconfigured(monkeypatch)
    out = asyncio.run(svc.parse_image_from_file_id(1, "file-1"))
    assert out["status"] == "error"
    assert out["error_code"] == "image_service_not_configured"
    assert "غير مهيأة" in out["error"]


def test_chart_levels_unconfigured_declared_arabic(monkeypatch):
    svc = _unconfigured(monkeypatch)
    out = asyncio.run(svc.chart_levels_from_file_id(1, "file-1"))
    assert out["error_code"] == "image_service_not_configured"
    assert "غير مهيأة" in out["error"]


def test_forward_handler_surfaces_declared_message():
    import pathlib
    src = pathlib.Path(
        "src/capitalguard/interfaces/telegram/forward_parsing_handler.py"
    ).read_text(encoding="utf-8")
    assert 'error_code") == "image_service_not_configured"' in src
    assert "خدمة تحليل الصور غير مهيأة" in src
