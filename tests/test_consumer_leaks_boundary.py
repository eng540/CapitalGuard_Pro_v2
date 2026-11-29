"""Consumer-reachable raw exception text: forwarding replay item, legacy publish
report, Telegram handler messages. SECRET negative controls."""
import logging
import types

import pytest

SECRET = "s3cr3t-consumer-leak-DO-NOT-LEAK-2e8f"


def _clean(caplog):
    for r in caplog.records:
        assert SECRET not in r.getMessage()
        if r.name.startswith("capitalguard"):
            assert r.exc_info is None


def test_forwarding_replay_failure_item_has_no_raw_exception_text(db_session, caplog):
    from datetime import timedelta
    from capitalguard.application.services.historical_forwarding_service import HistoricalForwardingService
    from tests.test_historical_forwarding_auto_progression import SOURCE_TIME, FakeProvider, _auto_batch

    batch, _, _, _ = _auto_batch(db_session, raw_text="#BTCUSDT LONG Entry 100 Stop 90 TP1 110 Futures")
    with caplog.at_level(logging.DEBUG):
        res = HistoricalForwardingService().auto_progress_canonical_batch(
            db_session, batch_id=batch.id, replay_end=SOURCE_TIME + timedelta(minutes=10),
            limit=3, provider=FakeProvider(error=RuntimeError(SECRET)))
    item = res["items"][0]
    assert item["status"] == "REPLAY_FAILED"
    assert item["error_type"] == "RuntimeError"
    assert "G5 evidence was preserved" in item["reason"]
    assert SECRET not in str(res)
    _clean(caplog)


@pytest.mark.asyncio
async def test_trade_service_publish_report_type_only(monkeypatch, caplog):
    import asyncio
    from capitalguard.application.services import trade_service as ts

    class _Repo:
        def __init__(self, s):
            pass

        def list_by_analyst(self, uid, only_active=True):
            return [types.SimpleNamespace(telegram_channel_id=-100)]

    class _Notifier:
        bot_username = "b"

        async def post_to_channel(self, *a, **k):
            raise RuntimeError(SECRET)

    monkeypatch.setattr(ts, "ChannelRepository", _Repo)
    svc = ts.TradeService.__new__(ts.TradeService)
    svc.notifier = _Notifier()
    with caplog.at_level(logging.DEBUG):
        _, report = await svc._publish_recommendation(types.SimpleNamespace(flush=lambda: None, add=lambda *a, **k: None), types.SimpleNamespace(id=1), 1, None)
    assert report["failed"][0]["reason"] == "RuntimeError"
    assert SECRET not in str(report)
    _clean(caplog)


async def _drive_handler(monkeypatch, name, caplog):
    from capitalguard.interfaces.telegram import conversation_handlers as ch

    sent = []

    async def fake_edit(query, text=None, **k):
        sent.append(text)

    async def no_timeout(*a, **k):
        return False

    class _Boom:
        @staticmethod
        def parse(data):
            raise RuntimeError(SECRET)

    monkeypatch.setattr(ch, "safe_edit_message", fake_edit)
    monkeypatch.setattr(ch, "handle_timeout", no_timeout)
    monkeypatch.setattr(ch, "update_creation_activity", lambda c: None)
    monkeypatch.setattr(ch, "clean_creation_state", lambda c: None)
    monkeypatch.setattr(ch, "CallbackBuilder", _Boom)

    async def _answer(*a, **k):
        return None

    query = types.SimpleNamespace(data="x", answer=_answer)
    update = types.SimpleNamespace(callback_query=query)
    context = types.SimpleNamespace(user_data={ch.DRAFT_KEY: {"token": "t" * 20}})
    with caplog.at_level(logging.DEBUG):
        fn = getattr(ch, name)
        while hasattr(fn, "__wrapped__"):
            fn = fn.__wrapped__
        await fn(update, context, db_session=None, db_user=None)
    return sent


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["review_handler", "channel_picker_handler"])
async def test_telegram_handler_unexpected_error_is_static(monkeypatch, caplog, name):
    sent = await _drive_handler(monkeypatch, name, caplog)
    assert sent and all(SECRET not in (t or "") for t in sent)
    _clean(caplog)
