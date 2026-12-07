"""After the handler fills a MARKET entry from the post-time candle, the financial consistency check runs again on the
filled value (Waffar follow-up 1). Offline, fakes only."""
import asyncio

from tests.test_historical_handler_routing import Env
from tests.test_historical_handler_routing import RAW
from types import SimpleNamespace

from capitalguard.interfaces.telegram import historical_forwarding_handler as h

MARKET_READING = {"status": "success", "data": {"asset": "ETHUSDT", "side": "LONG", "entry": None, "entry_kind": "MARKET",
                  "stop_loss": 90, "targets": [{"price": 130, "close_percent": 100}]}}
TEXT = "ETH long now at market, stop 90, target 130"


def _run(monkeypatch, candle_price):
    async def ai(text):
        return MARKET_READING

    async def fake_price(text, post_time, symbols=None, **k):
        return {"asset": "ETHUSDT", "price": candle_price, "source": "POST_TIME_CANDLE"}

    e = Env(monkeypatch, TEXT, ai=ai)
    e.records = []
    monkeypatch.setattr(h, "store_record", lambda session, rid, rec, model: e.records.append(rec) or h.WRITTEN)
    monkeypatch.setattr(h, "market_entry_price_waiting", fake_price)
    monkeypatch.setattr(h, "market_entry_price", fake_price)
    asyncio.run(RAW(e.update, e.context, SimpleNamespace(), SimpleNamespace(id=3)))
    return e


def test_a_candle_price_consistent_with_the_plan_is_filled_and_staged(monkeypatch):
    e = _run(monkeypatch, "100")
    assert len(e.staged) == 1 and str(e.staged[0]["entry"]) == "100"
    assert str(e.records[0]["market_entry"]["price"]) == "100"


def test_a_candle_price_that_contradicts_the_stop_is_not_filled_and_the_named_error_is_stored(monkeypatch):
    e = _run(monkeypatch, "85")   # LONG with the stop (90) ABOVE the filled entry (85): inconsistent
    assert len(e.staged) == 1
    assert e.staged[0]["entry"] is None   # never simulated from a contradicting price
    rec = e.records[0]
    assert "market_entry" not in rec and rec["needs_review"] is True   # no candle price is attached to the record
    fc = e.staged[0]["financial_consistency"]
    assert fc["is_consistent"] is False and "LONG_STOP_MUST_BE_BELOW_ENTRY" in fc["errors"]


def test_a_consistent_fill_stores_a_consistent_report(monkeypatch):
    e = _run(monkeypatch, "100")
    fc = e.staged[0]["financial_consistency"]
    assert fc["is_consistent"] is True and not fc["errors"]
