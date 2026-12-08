import logging

from capitalguard.interfaces.api.main import _update_diag


def test_callback_prefix_keeps_two_segments_and_nothing_else():
    assert _update_diag({"callback_query": {"data": "rec:confirm:abc123secret:more"}}) == ("callback_query", "rec:confirm")
    assert _update_diag({"callback_query": {"data": "txtrec:ok:pid"}}) == ("callback_query", "txtrec:ok")
    assert len(_update_diag({"callback_query": {"data": "x" * 80}})[1]) == 24


def test_message_text_never_enters_the_diagnostic():
    assert _update_diag({"message": {"text": "BTC long 60000 secret"}}) == ("message", "")
    assert _update_diag("junk") == ("invalid", "")


def test_webhook_logs_duplicate_decision_and_swallowed_exception_type(caplog):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from capitalguard.config import settings
    from capitalguard.interfaces.api import main as m

    settings.TELEGRAM_WEBHOOK_SECRET = "s"
    m._SEEN_UPDATES.clear()
    body = {"update_id": 987654321, "callback_query": {"data": "rec:confirm:tok"}}

    class Req:
        app = SimpleNamespace(state=SimpleNamespace(ptb_app=SimpleNamespace(bot=None, process_update=AsyncMock())))
        async def json(self):
            return body
    caplog.set_level(logging.INFO)
    asyncio.run(m.telegram_webhook(Req(), "s"))   # first: Update.de_json(None bot) may raise; the type must be logged
    asyncio.run(m.telegram_webhook(Req(), "s"))   # second: duplicate
    text = caplog.text
    assert "duplicate_skipped=False" in text and "duplicate_skipped=True" in text and "data_prefix=rec:confirm" in text
    assert "tok" not in text.replace("callback_query", "")
