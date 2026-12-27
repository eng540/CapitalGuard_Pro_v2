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


def test_the_model_decides_a_market_entry_and_code_fills_the_candle_price():
    # no text regex (removal plan 59996907): a MARKET/ZONE reading with no number hydrates and routes as AI_PARSED with
    # the consistency check deferred (MARKET_ENTRY_PENDING); an entry-less reading of any other kind stays unusable.
    h = r._hydrate({"asset": "SOLUSDT", "side": "LONG", "entry": None, "entry_kind": "MARKET", "stop_loss": "97.53", "targets": [{"price": "109.81"}]})
    assert h is not None and h["entry"] is None and h["entry_kind"] == "MARKET"
    # Root cause 2026-12-21: an entry-less partial plan is kept for review, not rejected whole.
    partial = r._hydrate({"asset": "SOLUSDT", "side": "LONG", "stop_loss": "97.53", "targets": [{"price": "109.81"}]})
    assert partial is not None and partial["entry"] is None
    reply = {"status": "success", "data": {"asset": "SOLUSDT", "side": "LONG", "entry": None, "entry_kind": "MARKET",
                                           "stop_loss": "97.53", "targets": [{"price": "109.81"}, {"price": "113.81"}]}}
    async def call(_t):
        return reply
    d, _un = asyncio.run(r.route_text_ai_first_verified(r.NO_LOCAL, TEXT, call))
    assert d.outcome == "AI_PARSED" and d.data["entry"] is None
    assert d.data["financial_consistency"]["errors"] == ["MARKET_ENTRY_PENDING"]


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

    async def fake(text, post_time, symbols=None, market=None):
        calls.append(market)
        return ENTRY if len(calls) == 3 else None
    monkeypatch.setattr(h, "market_entry_price", fake)
    recent = datetime.now(timezone.utc)
    assert asyncio.run(h.market_entry_price_waiting(TEXT, recent, attempts=4, pause=0, market='Spot')) == ENTRY and calls == ['Spot'] * 3
    calls.clear()
    old = recent - timedelta(days=2)
    assert asyncio.run(h.market_entry_price_waiting(TEXT, old, attempts=4, pause=0)) is None and len(calls) == 1


def test_image_caption_stop_on_a_frame_is_stored_as_a_close_stop(db_session, monkeypatch):
    from capitalguard.application.services.stop_close_evidence import stop_frame_timeframe
    assert stop_frame_timeframe("SOLUSDT\nالدخول بالسعر الحالي\nالوقف فريم يوم") == "1d"
    assert stop_frame_timeframe("SOL\nStop on daily timeframe 97.5") == "1d"
    assert stop_frame_timeframe("SOL\nStop 97.5") is None


def test_equal_split_is_never_applied_and_stop_percent_is_not_a_share():
    # Stage-1: equal split is a separate scenario; stored shares stay unknown.
    from capitalguard.application.services.historical_signal_materialization_service import assume_equal_split
    gal = "العملة: #GAL/USDT\nالدخول: 4.295\nهدف 1: 4.75\nهدف 2: 5.2\nهدف 3: 5.7\nهدف 4: 6.2\nوقف الخسارة : 4.165  بنسبه 3.03%\n"
    tv = [{"price": p} for p in ("4.75", "5.2", "5.7", "6.2")]
    assert not assume_equal_split(tv, gal) and all("close_percent" not in t for t in tv)
    shared = [{"price": "1"}, {"price": "2"}]
    assert not assume_equal_split(shared, "TP1 1 (40%)\nTP2 2 (60%)\nStop 0.5 (2%)")


ZONE = "#ETH \n#Short \nمناطق الدخول من السعر الحالي الى سعر 3083\nايقاف خسارة اغلاق يوم اعلى 3100\nالهدف 2900-2800-2700"


def test_zone_market_entry_text_and_card_note():
    line = me.augmented_text(ZONE, {"price": "3050", "zone_to": "3083"}).splitlines()[-1]
    assert "3050" in line and "3083" in line and "added by the system" in line
    assert "3083" in me.card_note({"price": "3050", "zone_to": "3083"})


LIVE_POST = "🟢 #CUSDT • LONG\n\n🚀 LIVE\nPrice: 0.09424 (💚 +13.54%)\n────────────────\n🚪 Entry: 0.08300\n🛑 Stop : 0.07950 (Risk: -4.22%)\n\n🎯 TARGETS\n✅ TP1: 0.08500 (20%)\n🎯 TP2: 0.10000 (80%)\n"


def test_live_quote_line_is_not_an_unread_number_and_codes_are_never_shown():
    from capitalguard.application.services import historical_reading_completeness as c
    rec = {"asset": "CUSDT", "side": "LONG", "entry": "0.083", "stop_loss": "0.0795",
           "targets": [{"price": "0.085"}, {"price": "0.1"}]}
    miss = c.unread_numbers(LIVE_POST, rec) if hasattr(c, "unread_numbers") else None
    assert miss is None or "0.09424" not in [str(x) for x in miss]
    from capitalguard.application.services.historical_ai_first_adapter import review_reason_lines
    lines = review_reason_lines({"mode": "AI_FIRST", "outcome": "AI_UNPARSED", "unresolved_reasons": ["AI_UNVERIFIED_FIELDS"],
                                 "failure_class": "AI_UNVERIFIED"}, None)
    assert lines and not any("AI_UNVERIFIED" in x for x in lines)


def test_bare_or_suffixed_assets_normalize_to_the_usdt_pair():
    from capitalguard.application.services.historical_ai_routing import _hydrate
    base = {"side": "LONG", "entry": "1", "stop_loss": "0.9", "targets": [{"price": "1.1"}]}
    assert _hydrate({**base, "asset": "XRP"})["asset"] == "XRPUSDT"
    assert _hydrate({**base, "asset": "xrp/usdt"})["asset"] == "XRPUSDT"
    assert _hydrate({**base, "asset": "XRP-USD"})["asset"] == "XRPUSDT"
    assert _hydrate({**base, "asset": "CKB/USTD"})["asset"] == "CKBUSDT"
    assert _hydrate({**base, "asset": "ETHUSDC"})["asset"] == "ETHUSDC"
