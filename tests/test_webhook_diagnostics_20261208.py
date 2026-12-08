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


def test_swallowed_exception_line_carries_type_kind_and_prefix_but_no_payload(caplog):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from capitalguard.config import settings
    from capitalguard.interfaces.api import main as m

    settings.TELEGRAM_WEBHOOK_SECRET = "s"
    m._SEEN_UPDATES.clear()
    body = {"update_id": 987654322, "callback_query": {"data": "txtrec:ok:PIDSECRET"}}

    class Req:
        app = SimpleNamespace(state=SimpleNamespace(ptb_app=SimpleNamespace(bot=None, process_update=AsyncMock(side_effect=KeyError("x")))))
        async def json(self):
            return body
    import capitalguard.interfaces.api.main as mm
    orig = mm.Update.de_json
    mm.Update.de_json = staticmethod(lambda d, b: object())
    try:
        caplog.set_level(logging.INFO)
        r = asyncio.run(m.telegram_webhook(Req(), "s"))
    finally:
        mm.Update.de_json = orig
    assert r == {"status": "ok"}
    line = [x for x in caplog.messages if x.startswith("Error processing Telegram update")]
    assert line and "(KeyError)" in line[0] and "kind=callback_query" in line[0] and "data_prefix=txtrec:ok" in line[0]
    assert "PIDSECRET" not in caplog.text
