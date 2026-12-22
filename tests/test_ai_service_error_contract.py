import sys
from pathlib import Path

import pytest
from fastapi import HTTPException

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ai_service"))

from main import ImageParseRequest, parse_trade_image  # noqa: E402
import main as ai_main  # noqa: E402


@pytest.mark.asyncio
async def test_image_provider_rate_limit_is_exposed_as_503(monkeypatch):
    class FakeManager:
        def __init__(self, **_kwargs):
            pass

        async def analyze_image(self):
            return {
                "status": "error",
                "error_code": "provider_rate_limited",
                "error": "AI provider is temporarily rate-limited; retry later.",
                "parser_path_used": "provider_rate_limited",
            }

    monkeypatch.setattr(ai_main, "ParsingManager", FakeManager)

    with pytest.raises(HTTPException) as caught:
        await parse_trade_image(
            ImageParseRequest(user_id=1, image_url="https://example.com/signal.png")
        )

    assert caught.value.status_code == 503
    assert caught.value.headers["Retry-After"] == "5"


@pytest.mark.asyncio
async def test_image_provider_unavailable_is_exposed_as_503(monkeypatch):
    class FakeManager:
        def __init__(self, **_kwargs):
            pass

        async def analyze_image(self):
            return {
                "status": "error",
                "error_code": "provider_unavailable",
                "error": "AI provider routes are unavailable; retry later.",
                "parser_path_used": "provider_unavailable",
            }

    monkeypatch.setattr(ai_main, "ParsingManager", FakeManager)

    with pytest.raises(HTTPException) as caught:
        await parse_trade_image(
            ImageParseRequest(user_id=1, image_url="https://example.com/signal.png")
        )

    assert caught.value.status_code == 503


@pytest.mark.asyncio
async def test_ai_observability_endpoints_are_public_and_non_provider_dependent(monkeypatch):
    monkeypatch.setattr(ai_main, "router_enabled", lambda: True)
    monkeypatch.setenv("RAILWAY_GIT_COMMIT_SHA", "e" * 40)
    identity = {"build_commit": "e" * 40, "build_commit_state": "declared"}

    assert await ai_main.health_check() == {"status": "ok", **identity}
    assert await ai_main.liveness_check() == {"status": "ok", "service": "ai-parsing", **identity}
    assert await ai_main.readiness_check() == {"status": "ok", "router_enabled": True, **identity}


@pytest.mark.asyncio
async def test_text_result_that_fails_response_validation_carries_validation_error_code(monkeypatch):
    from main import ParseRequest, parse_trade_text

    class FakeManager:
        def __init__(self, **_kwargs):
            pass

        async def analyze(self):
            # a success whose data cannot build the response model (a partial
            # reading with missing asset/side is kept since plan 3.4, so use a
            # shape that still cannot build: targets not a list)
            return {"status": "success", "data": {"asset": "X", "targets": "nope"}, "parser_path_used": "llm"}

    monkeypatch.setattr(ai_main, "ParsingManager", FakeManager)
    reply = await parse_trade_text(ParseRequest(user_id=1, text="some text here to parse"))
    assert reply.status == "error" and reply.error_code == "validation_error"


@pytest.mark.asyncio
async def test_text_no_signal_error_has_no_error_code(monkeypatch):
    from main import ParseRequest, parse_trade_text

    class FakeManager:
        def __init__(self, **_kwargs):
            pass

        async def analyze(self):
            return {"status": "error", "error": "no signal", "parser_path_used": "failed"}

    monkeypatch.setattr(ai_main, "ParsingManager", FakeManager)
    reply = await parse_trade_text(ParseRequest(user_id=1, text="some text here to parse"))
    assert reply.status == "error" and reply.error_code is None


@pytest.mark.asyncio
async def test_unexpected_llm_exception_is_a_coded_failure_not_a_silent_no_signal(monkeypatch, caplog):
    from main import ParseRequest, parse_trade_text
    from services import llm_parser, regex_parser

    async def boom(text):
        raise RuntimeError("SECRET-PROVIDER-TEXT")

    monkeypatch.setattr(llm_parser, "parse_with_llm", boom)
    monkeypatch.setattr(regex_parser, "parse_with_regex", lambda t, u: None)
    reply = await parse_trade_text(ParseRequest(user_id=1, text="some text here to parse"))
    assert reply.status == "error" and reply.error_code == "llm_unexpected"
    assert "SECRET-PROVIDER-TEXT" not in caplog.text


@pytest.mark.asyncio
async def test_llm_returning_nothing_stays_an_uncoded_no_signal(monkeypatch):
    from main import ParseRequest, parse_trade_text
    from services import llm_parser, regex_parser

    async def nothing(text):
        return None

    monkeypatch.setattr(llm_parser, "parse_with_llm", nothing)
    monkeypatch.setattr(regex_parser, "parse_with_regex", lambda t, u: None)
    reply = await parse_trade_text(ParseRequest(user_id=1, text="some text here to parse"))
    assert reply.status == "error" and reply.error_code is None


@pytest.mark.asyncio
async def test_regex_stage_exception_logs_type_only_no_secret_no_exc_info(monkeypatch, caplog):
    import logging

    from main import ParseRequest, parse_trade_text
    from services import llm_parser, regex_parser

    def boom(text, uid):
        raise RuntimeError("postgresql://user:SECRET-DB-PASSWORD@host/db")

    async def nothing(text):
        return None

    monkeypatch.setattr(regex_parser, "parse_with_regex", boom)
    monkeypatch.setattr(llm_parser, "parse_with_llm", nothing)
    caplog.set_level(logging.DEBUG)
    await parse_trade_text(ParseRequest(user_id=1, text="some text here to parse"))
    assert "SECRET-DB-PASSWORD" not in caplog.text
    assert all(rec.exc_info is None for rec in caplog.records if rec.name.endswith("parsing_manager"))
    assert any("RuntimeError" in rec.getMessage() for rec in caplog.records)
