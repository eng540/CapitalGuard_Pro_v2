"""A message whose market statements disagree has NO market: no replay, no signal, no default, no action buttons."""
from datetime import timedelta

import pytest
from sqlalchemy import select

from capitalguard.application.services.historical_semantic_materialization_service import HistoricalSemanticMaterializationService as S
from capitalguard.infrastructure.db.models import HistoricalSignal, Recommendation
from tests.test_historical_forwarding_auto_progression import FakeProvider, HistoricalForwardingService, SOURCE_TIME, _auto_batch, _candles


@pytest.mark.parametrize("text,expected", [
    ("Spot trade today", "SPOT"), ("SPOT", "SPOT"), ("perp", "FUTURES"), ("perpetual", "FUTURES"), ("Futures", "FUTURES"),
    ("spotlight on BTC", None), ("hotspot", None), ("futuristic", None), ("BTC", None),
])
def test_caption_market_words_use_word_boundaries(text, expected):
    assert S._market_value(text, None) == expected


@pytest.mark.parametrize("text", ["spot and futures", "FUTURES or SPOT?", "perp / spot"])
def test_caption_naming_both_markets_is_a_conflict_with_no_market(text):
    assert S._market_value(text, None) is None
    assert S._market_value(text, None, "FUTURES") is None            # the default never settles it
    assert S._market_value(text, {"market": "SPOT"}) is None         # even when the image agrees with one word


def test_conflicting_markets_block_replay_create_no_signal_and_show_unspecified(db_session, caplog):
    import logging
    caplog.set_level(logging.WARNING)
    batch, receipt, _, _ = _auto_batch(db_session, raw_text="#BTCUSDT LONG Entry 100 Stop 90 TP1 110 Futures or spot")
    result = HistoricalForwardingService().auto_progress_canonical_batch(
        db_session, batch_id=batch.id, replay_end=SOURCE_TIME + timedelta(minutes=10), limit=3, provider=FakeProvider(_candles(high=111)))
    assert db_session.execute(select(HistoricalSignal)).scalars().all() == []
    assert db_session.execute(select(Recommendation)).scalars().all() == []
    assert result["items"][0]["status"] == "REVIEW_REQUIRED" and result["items"][0]["reason"] == "AUTO_PROGRESS_BLOCKED:SEMANTIC_REVIEW_REQUIRED"
    gate = [r.getMessage() for r in caplog.records if "Semantic gate blocked" in r.getMessage()]
    assert gate and "status=CONFLICT" in gate[0] and "market" in gate[0]
    assert "conflicting=['market']" in gate[0]
    from capitalguard.interfaces.telegram.historical_forwarding_handler import _mark_market_assumption
    data = {"asset": "BTCUSDT", "side": "LONG", "entry": "100", "stop_loss": "90", "targets": [{"price": "110"}]}
    marked = _mark_market_assumption(data, {"market_resolution": {"source": "CONFLICT", "value": None}})
    assert "market" not in marked and marked.get("market_source") != "ASSUMED"
    from capitalguard.interfaces.telegram.presentation_adapter import build_single_result_card
    card = build_single_result_card(marked, source_title="s")
    assert "غير محدد" in card.text and "افتراضي" not in card.text
    buttons = [] if card.reply_markup is None else [b.callback_data or "" for row in card.reply_markup.inline_keyboard for b in row]
    assert not any(w in x.lower() for x in buttons for w in ("create", "confirm", "save", "activate", "publish"))
