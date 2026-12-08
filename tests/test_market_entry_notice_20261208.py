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


def _build(monkeypatch, entry, kind="MARKET", candle="1446.94"):
    async def read(raw, uid): return _decision(entry, kind)
    async def candle_fn(raw, date, asset): return {"price": candle, "asset": asset}
    monkeypatch.setattr(tsh, "read_signal_text", read)
    monkeypatch.setattr(tsh, "_resolve_market_entry", candle_fn)
    return asyncio.run(tsh.build_preview_from_text("x", 1, 5, None))


def test_candle_entry_is_flagged_and_card_says_so(monkeypatch):
    p = _build(monkeypatch, None)
    assert p["entry"] == "1446.94" and p["entry_resolved_from_market"] is True
    assert NOTICE in tsh.render_preview_card(p)


def test_a_number_the_reader_returned_is_never_replaced(monkeypatch):
    p = _build(monkeypatch, 3000)
    assert p["entry"] == 3000 and not p.get("entry_resolved_from_market")
    assert NOTICE not in tsh.render_preview_card(p)


def test_no_candle_no_notice(monkeypatch):
    p = _build(monkeypatch, None, candle=None)
    assert p["entry"] is None and NOTICE not in tsh.render_preview_card(p)


def test_editing_the_entry_clears_the_notice(monkeypatch):
    p = _build(monkeypatch, None)
    tsh._EDIT_REGISTRY[(5, 9)] = {"pid": p["pid"], "field": "entry"}
    sent = []

    class M:
        chat_id = 5; text = "3000"
        reply_to_message = SimpleNamespace(message_id=9)
        async def reply_text(self, t, **k): sent.append(t)
        async def reply_html(self, t, **k): sent.append(t)
    ctx = SimpleNamespace(user_data={tsh.PREVIEW_KEY: p}, bot=None)
    asyncio.run(tsh.text_signal_correction(SimpleNamespace(message=M()), ctx))
    assert p["entry"] == Decimal("3000") and "entry_resolved_from_market" not in p
    assert sent and NOTICE not in sent[-1]


def test_editing_another_field_keeps_the_notice(monkeypatch):
    p = _build(monkeypatch, None)
    tsh._EDIT_REGISTRY[(5, 9)] = {"pid": p["pid"], "field": "stop_loss"}

    class M:
        chat_id = 5; text = "3200"
        reply_to_message = SimpleNamespace(message_id=9)
        async def reply_text(self, t, **k): pass
        async def reply_html(self, t, **k): pass
    ctx = SimpleNamespace(user_data={tsh.PREVIEW_KEY: p}, bot=None)
    asyncio.run(tsh.text_signal_correction(SimpleNamespace(message=M()), ctx))
    assert p["entry_resolved_from_market"] is True


def test_prompt_keeps_a_written_number_next_to_the_word_market():
    import importlib, sys, pathlib
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
    from ai_service.services import llm_parser
    p = llm_parser.SYSTEM_PROMPT_TEXT
    assert 'market entry 3000' in p and "a written number is never dropped" in p
