"""Step c of the model-decides plan (59996907): a post the model reads as ANALYSIS, TEST or SHOWCASE is never
staged and never simulated, whatever numbers it contains (#170 bearish analysis, #171 test post)."""
import asyncio
from types import SimpleNamespace

from capitalguard.application.services import historical_ai_routing as r


def _reply(kind):
    return {"status": "success", "data": {"asset": "BTCUSDT", "side": "LONG", "entry": 100, "stop_loss": 90,
            "targets": [{"price": 110, "close_percent": 100}], "message_kind": kind}}


def _run(reply):
    loc = SimpleNamespace(data={}, parse_status="UNPARSED", parser_path="none")
    async def call(_):
        return reply
    return asyncio.run(r.route_text_ai_first(loc, "some post text", call))


def test_analysis_test_showcase_are_never_staged():
    for kind in ("ANALYSIS", "TEST", "SHOWCASE"):
        d = _run(_reply(kind))
        assert d.outcome == r.NON_SIGNAL, kind
        assert d.stage is False
        assert d.failure_class == "AI_NON_TRADE_" + kind
        assert d.data == {}


def test_signal_and_update_kinds_pass_through():
    for kind in ("SIGNAL", "UPDATE", "CLOSED_REPORT"):
        d = _run(_reply(kind))
        assert d.outcome == r.AI_PARSED, kind
        assert d.stage is True


def test_absent_message_kind_behaves_as_before():
    reply = {"status": "success", "data": {"asset": "BTCUSDT", "side": "LONG", "entry": 100, "stop_loss": 90,
             "targets": [{"price": 110, "close_percent": 100}]}}
    d = _run(reply)
    assert d.outcome == r.AI_PARSED and d.stage is True
