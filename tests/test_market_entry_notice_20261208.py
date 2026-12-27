"""When the entry on a draft card came from a candle (reader gave no number, entry_kind MARKET), the card says so.
A number the reader returned is never replaced; an analyst edit of the entry clears the notice."""
import asyncio
from decimal import Decimal
from types import SimpleNamespace

from capitalguard.interfaces.telegram import text_signal_handler as tsh

NOTICE = "مأخوذ من سعر السوق وقت الرسالة"


def _decision(entry, kind="MARKET"):
    return SimpleNamespace(stage=True, data={"asset": "ETHUSDT", "side": "SHORT", "entry": entry, "entry_kind": kind,
                                            "stop_loss": 3100, "targets": [{"price": 2900}]})


def _build(monkeypatch, entry, kind="MARKET", candle="2950"):  # consistent with SHORT stop 3100 / target 2900
    async def read(raw, uid): return _decision(entry, kind)
    async def candle_fn(raw, date, asset, market=None):
        return {"price": candle, "source": "POST_TIME_CANDLE", "asset": asset,
                "market": "FUTURES", "at": "2026-12-21T17:19:00+00:00",
                "candle_at": "2026-12-21T17:19:00+00:00"} if candle else None
    monkeypatch.setattr(tsh, "read_signal_text", read)
    monkeypatch.setattr(tsh, "_resolve_market_entry", candle_fn)
    return asyncio.run(tsh.build_preview_from_text("x", 1, 5, None))


def test_candle_entry_is_flagged_and_card_says_so(monkeypatch):
    p = _build(monkeypatch, None)
    assert p["entry"] == "2950" and p["entry_resolved_from_market"] is True
    assert "2950" in tsh.render_preview_card(p) and NOTICE not in tsh.render_preview_card(p)


def test_a_number_the_reader_returned_is_never_replaced(monkeypatch):
    p = _build(monkeypatch, 3000)
    assert p["entry"] == 3000 and not p.get("entry_resolved_from_market")
    assert NOTICE not in tsh.render_preview_card(p)


def test_no_candle_no_notice(monkeypatch):
    p = _build(monkeypatch, None, candle=None)
    assert p["entry"] is None and NOTICE not in tsh.render_preview_card(p)


def test_editing_the_entry_clears_the_notice(monkeypatch):
    p = dict(_build(monkeypatch, None), order_type="MARKET")
    edited = tsh._apply_values_text(p, "entry=3000\ntargets=2900@100")
    assert edited["entry"] == Decimal("3000") and "entry_resolved_from_market" not in edited
    assert NOTICE not in tsh.render_preview_card(edited)


def test_editing_another_field_keeps_the_notice(monkeypatch):
    p = dict(_build(monkeypatch, None), order_type="MARKET")
    edited = tsh._apply_values_text(p, "stop=3200\ntargets=2900@100")
    assert edited["stop_loss"] == Decimal("3200") and edited["entry_resolved_from_market"] is True
    assert NOTICE not in tsh.render_preview_card(edited)


def test_prompt_keeps_a_written_number_next_to_the_word_market():
    import importlib, sys, pathlib
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
    from ai_service.services import llm_parser
    p = llm_parser.SYSTEM_PROMPT_TEXT
    assert 'market entry 3000' in p and "a written number is never dropped" in p
