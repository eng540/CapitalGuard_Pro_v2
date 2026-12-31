"""order_type=STOP_MARKET labelled selector (live attempts 2026-12-31):
the AI reader prompt named only the spaced natural form "stop market", so
the reading dropped the labelled underscore selector twice. The prompt must
name the labelled form; the checker already accepts it as evidence and must
keep doing so. No local interpreter: the AI still decides the reading."""
from pathlib import Path

from capitalguard.application.services.single_truth_extraction import (
    parse_reading, verify)

ROOT = Path(__file__).resolve().parents[1]


def _prompt() -> str:
    # The module imports ai_service helpers; read the prompt text instead of
    # executing it, so the test needs no ai_service environment.
    return (ROOT / "ai_service" / "services" / "single_truth_reader.py").read_text(
        encoding="utf-8")


def test_prompt_names_labelled_stop_market_selector():
    prompt = _prompt()
    assert "order_type=STOP_MARKET" in prompt
    assert "never read it as plain MARKET or as the stop_loss" in prompt


def test_checker_accepts_labelled_stop_market_evidence():
    text = ("BTCUSDT LONG Futures | order_type=STOP_MARKET | "
            "Entry: 50000 | SL: 49000 | TP1: 51000")
    reading = parse_reading({
        "message_kind": "SIGNAL", "claim_kind": "NONE", "signal_count": 1,
        "asset": {"value": "BTCUSDT", "evidence": "BTCUSDT"},
        "side": {"value": "LONG", "source": "STATED", "evidence": "LONG"},
        "entry_kind": "SINGLE",
        "entries": [{"price": "50000", "price_to": None, "pct": None,
                     "evidence": "Entry: 50000"}],
        "stop_loss": {"value": "49000", "evidence": "SL: 49000"},
        "targets": [{"price": "51000", "price_to": None, "pct": None,
                     "evidence": "TP1: 51000"}],
        "market": {"value": "FUTURES", "evidence": "Futures"},
        "order_type": {"value": "STOP_MARKET",
                       "evidence": "order_type=STOP_MARKET"},
        "leverage": {"value": None, "evidence": ""},
        "unpriced_entries": False,
    })
    assert reading.order_type == "STOP_MARKET"
    failures = [f for f in verify(text, reading) if f.blocking]
    assert failures == []
