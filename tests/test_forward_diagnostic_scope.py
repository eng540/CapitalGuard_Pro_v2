"""Diagnostics reference a private reply without logging values or guessing the failure class."""
import asyncio
import logging
import re

import pytest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from capitalguard.interfaces.telegram import historical_forward_diagnostic as diag
from capitalguard.interfaces.telegram.historical_forwarding_handler import _reject_unstaged


def test_generic_no_save_words_are_unchanged_but_same_text_has_distinct_exact_traces(caplog):
    async def answer(mid, outcome, failure):
        message = SimpleNamespace(message_id=mid, reply_text=AsyncMock())
        trace = diag.ForwardDiagnostic(channel_origin=True)
        trace.read("text", outcome, failure)
        await _reject_unstaged(message, "NON_SIGNAL", diagnostic=trace, diagnostic_reason="TEXT_READER_REFUSAL")
        message.reply_text.assert_awaited_once()
        reply = message.reply_text.await_args
        assert reply.kwargs["reply_parameters"].message_id == mid
        return reply.args[0].rsplit(" ", 1)[-1], reply.args[0]

    with caplog.at_level(logging.INFO, logger=diag.log.name):
        first, first_reply = asyncio.run(answer(226349, "NON_SIGNAL", "AI_NO_SIGNAL"))
        second, second_reply = asyncio.run(answer(226350, "NON_SIGNAL", "AI_NON_TRADE_TEST"))
        third, _ = asyncio.run(answer(226351, "fixture_private_outcome", "fixture_private_failure\nnew_line"))
    assert len({first, second, third}) == 3 and all(re.fullmatch(r"[a-f0-9]{32}", r) for r in (first, second, third))
    assert first_reply.splitlines()[0] == second_reply.splitlines()[0]
    assert first_reply.endswith(first) and second_reply.endswith(second)
    msg = "\n".join(r.getMessage() for r in caplog.records if r.name == diag.log.name)
    assert f"ref={first} reason=TEXT_READER_REFUSAL_AI_NO_SIGNAL" in msg
    assert f"ref={second} reason=TEXT_READER_REFUSAL_AI_NON_TRADE_TEST" in msg
    assert f"ref={third} reason=TEXT_READER_REFUSAL_OTHER" in msg
    for private in ("226349", "226350", "226351", "fixture_private_outcome", "fixture_private_failure", "new_line"):
        assert private not in msg


def test_immediate_transport_rejection_does_not_log_a_delivered_reference(caplog):
    delivery = AsyncMock(side_effect=RuntimeError("fixture delivery failure"))
    msg = SimpleNamespace(message_id=668899, reply_text=delivery)
    diagnostic = diag.ForwardDiagnostic(channel_origin=True)
    diagnostic.read("text", "NON_SIGNAL", "AI_NO_SIGNAL")
    with caplog.at_level(logging.INFO, logger=diag.log.name):
        with pytest.raises(RuntimeError, match="fixture delivery failure"):
            asyncio.run(_reject_unstaged(msg, "NON_SIGNAL", diagnostic=diagnostic,
                                         diagnostic_reason="TEXT_READER_REFUSAL"))
    delivery.assert_awaited_once()
    assert not [r for r in caplog.records if r.name == diag.log.name]


def test_forward_diagnostic_sink_failure_does_not_change_sent_reply_or_log_raw_error(monkeypatch, caplog):
    def bad_sink(*args):
        raise OSError('PRIVATE_RAW_ERROR')

    from capitalguard.interfaces.telegram import historical_forward_diagnostic as diag
    monkeypatch.setattr(diag.log, 'info', bad_sink)
    message = SimpleNamespace(message_id=9801, reply_text=AsyncMock())
    diagnostic = diag.ForwardDiagnostic(channel_origin=True, immediate=True)
    asyncio.run(diagnostic.reply(message, 'Not saved', 'TEXT_READER_REFUSAL'))
    message.reply_text.assert_awaited_once()
    assert 'مرجع التشخيص:' in message.reply_text.await_args.args[0]
    assert 'forward_diagnostic:emit' in caplog.text and 'OSError' in caplog.text
    assert 'PRIVATE_RAW_ERROR' not in caplog.text and '9801' not in caplog.text
