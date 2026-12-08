"""Shadow-comparison finding (saved case lv04): the model returned the perpetual marker "BTCUSDT.P" and the AI-first
hydrate turned it into "BTCUSDT.PUSDT", a symbol no feed knows. The marker is not part of the symbol."""
import asyncio
import pytest
from capitalguard.application.services import historical_ai_routing as r


def _asset(raw):
    d = {"asset": raw, "side": "SHORT", "entry": 60500, "stop_loss": 61100, "targets": [{"price": 59200, "close_percent": 0}]}
    return r._hydrate(d)["asset"]


@pytest.mark.parametrize("raw,want", [
    ("BTCUSDT.P", "BTCUSDT"), ("btcusdt.p", "BTCUSDT"), ("ETHUSDT.PERP", "ETHUSDT"),
    ("ETH.P", "ETHUSDT"), ("SOL/USDT.P", "SOLUSDT"),
])
def test_perp_marker_is_stripped(raw, want):
    assert _asset(raw) == want


@pytest.mark.parametrize("raw,want", [("BTCUSDT", "BTCUSDT"), ("XRP", "XRPUSDT"), ("XRP/USD", "XRPUSDT"), ("CKB/USTD", "CKBUSDT"), ("ETHUSDC", "ETHUSDC")])
def test_other_forms_unchanged(raw, want):
    assert _asset(raw) == want


def test_routing_end_to_end_keeps_clean_symbol():
    async def call(_t):
        return {"status": "success", "data": {"asset": "BTCUSDT.P", "side": "SHORT", "entry": 60500, "stop_loss": 61100,
                "targets": [{"price": 59200, "close_percent": 0}, {"price": 58000, "close_percent": 0}]}}
    d = asyncio.run(r.route_text_ai_first(r.NO_LOCAL, "BTCUSDT.P SHORT entry 60500 sl 61100 tp 59200 58000", call))
    assert d.outcome == r.AI_PARSED and d.data["asset"] == "BTCUSDT"


@pytest.mark.parametrize("raw", [".P", ".PERP", " .p "])
def test_bare_marker_is_unusable_not_usdt(raw):
    d = {"asset": raw, "side": "LONG", "entry": 100, "stop_loss": 90, "targets": [{"price": 110, "close_percent": 0}]}
    assert r._hydrate(d) is None
