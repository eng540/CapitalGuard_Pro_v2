"""P0-3 (owner 57319353): the close-conditioned stop travels through the LIVE AI_FIRST path (/ai/parse reply ->
hydrate -> gate -> routing record -> adapter -> semantic projection). SINGLE_TRUTH is not used.
Replies are SIMULATED; these prove the system around the AI, not what the real model answers."""
import asyncio

from capitalguard.application.services import historical_ai_routing as r
from capitalguard.application.services import historical_ai_first_adapter as adapter
from capitalguard.application.services.historical_ai_shadow import gate_ai_decision, live_record
from capitalguard.application.services.historical_single_truth import projection_from_record
from capitalguard.application.services.stop_close_evidence import normalize_stop_close, stop_close_in_text

CLOSE_POST = "SUI/USDT LONG\nEntry: 0.8800\nTP1 0.9400\nTP2 0.9900\nSL: 0.8591 (stop only on a daily close below)"
AR_CLOSE = "العملة: DUSKUSDT\nالدخول: 0.12422\nهدف1: 0.135\nهدف2: 0.144\nوقف الخسارة: 0.11\nوقف الخسارة مشروط باغلاق شمعة : 1d"
PLAIN_POST = "SAGA/USDT LONG\nEntry: 0.5000\nTP1 0.5500\nTP2 0.6000\nTP3 0.6500\nSL: 0.4500"


def _reply(asset, side, entry, stop, targets, stop_close=None):
    d = {"asset": asset, "side": side, "entry": entry, "stop_loss": stop, "targets": [{"price": t} for t in targets]}
    if stop_close is not None:
        d["stop_close"] = stop_close
    return {"status": "success", "data": d}




def _route(text, reply):
    async def call(_t):
        return reply
    decision, unread = asyncio.run(r.route_text_ai_first_verified(r.NO_LOCAL, text, call))
    decision, contract = gate_ai_decision(decision, text, r.NO_LOCAL)
    rec = live_record(decision, text, r.NO_LOCAL, None, contract)
    return decision, rec


def test_evidence_needs_close_word_and_timeframe():
    assert stop_close_in_text(CLOSE_POST, "1d")
    assert stop_close_in_text(AR_CLOSE, "1D")
    assert not stop_close_in_text(PLAIN_POST, "1d")
    assert not stop_close_in_text("SL 0.45 daily target", "1d")          # timeframe word without a close word
    assert not stop_close_in_text("stop on close below 0.45", "1d")       # close word without the timeframe
    assert not stop_close_in_text(CLOSE_POST, "4h")                       # a different timeframe than the post states
    assert normalize_stop_close("1D") == "1d" and normalize_stop_close("daily") is None


def test_ai_first_reading_carries_a_verified_stop_close_to_the_projection():
    d, rec = _route(CLOSE_POST, _reply("SUIUSDT", "LONG", "0.8800", "0.8591", ["0.9400", "0.9900"], "1d"))
    assert d.outcome == "AI_PARSED" and d.data["stop_close"] == "1d"
    assert rec["final_reading"]["stop_close"] == "1d"
    out = adapter.adapt(rec, CLOSE_POST)
    assert out is not None and out["reading"]["stop_close"] == "1d"
    proj = projection_from_record(out, {}, None)
    assert proj["canonical"]["stop_close"] == "1d"


def test_unverified_stop_close_is_flagged_and_sent_to_review_never_consumed():
    d, rec = _route(PLAIN_POST, _reply("SAGAUSDT", "LONG", "0.5000", "0.4500", ["0.5500", "0.6000", "0.6500"], "1d"))
    assert d.outcome == "AI_UNVERIFIED" and "stop_close" in d.conflicts
    assert d.data["stop_close"] == "1d"   # flag-only (59996907): the value stays in the record, the flag blocks consumption
    assert adapter.adapt(rec, PLAIN_POST) is None     # review path: the stop is not silently turned into a touch stop


def test_plain_stop_has_no_stop_close_and_still_consumes():
    d, rec = _route(PLAIN_POST, _reply("SAGAUSDT", "LONG", "0.5000", "0.4500", ["0.5500", "0.6000", "0.6500"]))
    assert d.outcome == "AI_PARSED"
    out = adapter.adapt(rec, PLAIN_POST)
    assert out is not None and "stop_close" not in out["reading"]
    assert len(out["reading"]["targets"]) == 3        # SAGA: three targets kept


def test_ai_service_serializer_keeps_stop_close_and_hold_target():
    import importlib.util, pathlib, sys, types
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "ai_service"))
    from main import _serialize_data_for_response as ser
    out = ser({"asset": "SUIUSDT", "side": "LONG", "entry": "1", "stop_loss": "0.9", "targets": [{"price": "2", "close_percent": 0}],
               "stop_close": "1D", "hold_target": {"low": 1, "high": 2}})
    assert out["stop_close"] == "1d" and out["hold_target"] == {"low": 1, "high": 2}
    assert ser({"asset": "A", "side": "LONG", "entry": "1", "stop_loss": "0.9", "targets": []})["stop_close"] is None
