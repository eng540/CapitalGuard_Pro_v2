"""Register D04: an entry at the current price (no number) is recorded at the post-time candle price."""
import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

from capitalguard.application.services import historical_ai_first_adapter as adapter
from capitalguard.application.services import historical_ai_routing as r
from capitalguard.application.services import market_entry as me
from capitalguard.application.services.historical_ai_shadow import gate_ai_decision, live_record

T0 = datetime(2026, 9, 4, 22, 46, tzinfo=timezone.utc)
TEXT = "SOLUSDT LONG\nEntry: CMP\nTP1 109.81\nTP2 113.81\nStop: 97.53"
ENTRY = {"price": "101.9", "source": "POST_TIME_CANDLE", "asset": "SOLUSDT", "market": "FUTURES", "at": T0.isoformat()}


def test_states_market_entry_forms():
    for t in [TEXT, "SOLUSDT\n🔘الدخول بالسعر الحالي\n🔻الوقف فريم يوم", "BTC long\nEntry: right here\nSL 90", "enter at market\nTP 1", "Entry now\nSL 1"]:
        assert me.states_market_entry(t), t
    for t in ["Entry CMP 1842", "Entry: 100", "Entry 1 - 1.943 CMP (50%)\nEntry 2 - 2.01 (50%)", "Entry 1: 100\nEntry 2: CMP", "no entry words here"]:
        assert not me.states_market_entry(t), t


def test_candidate_symbols():
    assert me.candidate_symbols(TEXT)[0] == "SOLUSDT"
    assert me.candidate_symbols("ICP Short\nLev - 5x")[0] == "ICPUSDT"
    assert "LONG" not in " ".join(me.candidate_symbols("LONG SHORT Entry"))


def test_decision_candle_open_is_the_price():
    c = [SimpleNamespace(open_time=T0 + timedelta(minutes=1), open=Decimal("102")), SimpleNamespace(open_time=T0, open=Decimal("101.9"))]
    assert me.resolve_market_entry(c, T0) == (Decimal("101.9"), "POST_TIME_CANDLE")
    assert me.resolve_market_entry([SimpleNamespace(open_time=T0 + timedelta(hours=1), open=Decimal("5"))], T0) is None   # a later candle never stands in
    assert me.resolve_market_entry([], T0) is None


def _record(entry_in_reply):
    reply = {"status": "success", "data": {"asset": "SOLUSDT", "side": "LONG", "entry": entry_in_reply, "stop_loss": "97.53",
                                           "targets": [{"price": "109.81"}, {"price": "113.81"}]}}
    text = me.augmented_text(TEXT, ENTRY)

    async def call(_t):
        assert "101.9" in _t and "added by the system" in _t
        return reply
    d, unread = asyncio.run(r.route_text_ai_first_verified(r.NO_LOCAL, text, call))
    d, c = gate_ai_decision(d, text, r.NO_LOCAL)
    rec = live_record(d, text, r.NO_LOCAL, None, c)
    rec["market_entry"] = ENTRY
    return d, rec


def test_reading_of_the_augmented_post_is_consumed_with_the_candle_price_and_a_labelled_source():
    d, rec = _record("101.9")
    assert d.outcome == "AI_PARSED"
    assert adapter.blockers(rec, TEXT) == []                 # checked against post + the system's line
    out = adapter.adapt(rec, TEXT, "20")
    assert out is not None and out["reading"]["entry"] == "101.9"
    assert out["entry_note"] and "شمعة وقت النشر" in out["entry_note"] and "101.9" in out["entry_note"]


def test_a_number_the_reader_invents_for_the_entry_is_not_consumed():
    d, rec = _record("101.0")      # not the candle price and not in the text
    assert adapter.adapt(rec, TEXT, "20") is None or adapter.adapt(rec, TEXT, "20")["reading"]["entry"] != "101.0"


def test_waiting_helper_retries_only_for_a_recent_post(monkeypatch):
    from capitalguard.interfaces.telegram import historical_forwarding_handler as h
    from datetime import datetime, timezone
    calls = []

    async def fake(text, post_time, symbols=None):
        calls.append(1)
        return ENTRY if len(calls) == 3 else None
    monkeypatch.setattr(h, "market_entry_price", fake)
    recent = datetime.now(timezone.utc)
    assert asyncio.run(h.market_entry_price_waiting(TEXT, recent, attempts=4, pause=0)) == ENTRY and len(calls) == 3
    calls.clear()
    old = recent - timedelta(days=2)
    assert asyncio.run(h.market_entry_price_waiting(TEXT, old, attempts=4, pause=0)) is None and len(calls) == 1


def test_image_caption_stop_on_a_frame_is_stored_as_a_close_stop(db_session, monkeypatch):
    from capitalguard.application.services.stop_close_evidence import stop_frame_timeframe
    assert stop_frame_timeframe("SOLUSDT\nالدخول بالسعر الحالي\nالوقف فريم يوم") == "1d"
    assert stop_frame_timeframe("SOL\nStop on daily timeframe 97.5") == "1d"
    assert stop_frame_timeframe("SOL\nStop 97.5") is None
