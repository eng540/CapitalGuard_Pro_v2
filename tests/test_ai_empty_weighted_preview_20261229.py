import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from capitalguard.interfaces.telegram import text_signal_handler as tsh

WEIGHTED = "BTCUSDT LONG Futures Entry 1 48800 (60%) Entry 2 48400 (40%) SL 47900 TP1 49400 TP2 49900"


def _decision(stage, data=None, failure=None):
    return SimpleNamespace(stage=stage, data=data or {}, failure_class=failure)


def test_transient_failure_retried_once_then_weighted_preview(monkeypatch):
    good = _decision(True, {
        "asset": "BTCUSDT", "side": "LONG", "market": "FUTURES", "entry": "48800",
        "entry_kind": "LADDER", "stop_loss": "47900",
        "entry_levels": [{"price": "48800", "weight_pct": "60"},
                         {"price": "48400", "weight_pct": "40"}],
        "targets": [{"price": "49400", "close_percent": None},
                    {"price": "49900", "close_percent": None}],
    })
    read = AsyncMock(side_effect=[_decision(False, failure="AI_PROVIDER_UNAVAILABLE"), good])
    monkeypatch.setattr(tsh, "read_signal_text", read)
    preview = asyncio.run(tsh.build_preview_from_text(WEIGHTED, 1, 2, None))
    assert read.await_count == 2
    assert preview["asset"] == "BTCUSDT"
    assert preview["entry_terms"] == [{"price": "48800", "weight": "60"},
                                       {"price": "48400", "weight": "40"}]
    assert "reader_failure" not in preview


def test_persistent_failure_named_not_silent_empty(monkeypatch):
    read = AsyncMock(return_value=_decision(False, failure="AI_MALFORMED_OUTPUT"))
    monkeypatch.setattr(tsh, "read_signal_text", read)
    preview = asyncio.run(tsh.build_preview_from_text(WEIGHTED, 1, 2, None))
    assert read.await_count == 2  # one bounded retry, never a loop
    assert preview["reader_failure"] == "AI_MALFORMED_OUTPUT"
    card = tsh.render_preview_card(preview)
    assert "لم تكتمل قراءة الذكاء" in card
    assert "جواب الذكاء غير صالح الشكل" in card
    buttons = [b.callback_data for row in tsh.preview_keyboard(preview).inline_keyboard for b in row]
    assert any(str(b).startswith("txtrec:ai:") for b in buttons)


def test_no_signal_not_retried(monkeypatch):
    read = AsyncMock(return_value=_decision(False, failure="AI_NO_SIGNAL"))
    monkeypatch.setattr(tsh, "read_signal_text", read)
    preview = asyncio.run(tsh.build_preview_from_text(WEIGHTED, 1, 2, None))
    assert read.await_count == 1
    assert preview["reader_failure"] == "AI_NO_SIGNAL"
