"""Returned-error typing: exception text must not travel
inside result objects toward callers (user notifications, DB event payloads).

Follow-up to B2b-3. Remaining pinned site after the B26 dead-code removal
(binance_exec and system_monitor were deleted as proven-unwired):
parsing_service.extract_trade_data outer except: ParsingResult.error_message
carries only the exception class name (no consumer reads it today; verified
by repo-wide consumer trace).
"""
import types

import pytest

SECRET = "s3cr3t-api-key-DO-NOT-LEAK-9f8e7d"


@pytest.mark.asyncio
async def test_parsing_result_error_message_is_type_only(monkeypatch):
    from capitalguard.application.services import parsing_service

    import contextlib

    class FakeRepo:
        def __init__(self, session):
            self.session = session

        def add_attempt(self, user_id, raw_content):
            return types.SimpleNamespace(id=1)

        def get_active_templates(self, user_id):
            return []

        def update_attempt(self, **kw):
            pass

    @contextlib.contextmanager
    def fake_scope():
        yield object()

    monkeypatch.setattr(parsing_service, "session_scope", fake_scope)
    svc = parsing_service.ParsingService(parsing_repo_class=FakeRepo)
    svc._find_recent_same_content_attempt = lambda session, user_id, content: None

    def boom(cleaned):
        raise RuntimeError(SECRET)

    svc._apply_ner_fallback = boom
    res = await svc.extract_trade_data("BUY BTC 50000 49000 52000", 1)
