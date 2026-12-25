"""Final MARKET approval card must name its venue (Spot vs Futures).

Regression: two otherwise-identical signed MARKET previews differing only
in market rendered byte-identical final cards, so the approver could not
see which venue they were approving. FIXED previews keep their existing
rendering (their market/order line is appended by show_review_card).
"""
from copy import deepcopy

from capitalguard.application.services.telegram_market_entry import REVIEW_KEY
from capitalguard.interfaces.telegram.ui_texts import build_review_text_with_price


def _market_draft(market, side="LONG"):
    return {
        "asset": "BTCUSDT",
        "side": side,
        "market": market,
        "order_type": "MARKET",
        "stop_loss": "95",
        "targets": [{"price": "110", "close_percent": 100}],
        REVIEW_KEY: {"preview": {
            "market": market,
            "entry": "100",
            "market_entry_band": {"min": "99.9", "max": "100.1"},
            "market_slippage_pct": "0.10",
            "market_review_observed_at": "2026-12-21T00:00:00+00:00",
            "market_review_expires_at": "2026-12-21T00:10:00+00:00",
            "worst_case_reward_risk_ratio": "2",
            "publication": {"channels": [{"title": "قناة"}]},
        }},
    }


def test_market_spot_and_futures_cards_differ_and_name_the_market():
    spot = build_review_text_with_price(_market_draft("Spot"))
    futures = build_review_text_with_price(_market_draft("Futures"))
    assert spot != futures
    # face 2k: direction on the header line, market on its own line
    assert "📈 LONG" in spot and "🪙 Spot" in spot
    assert "Futures" not in spot
    assert "📈 LONG" in futures and "⚡ Futures" in futures
    assert "Spot" not in futures


def test_market_short_futures_card_names_direction_and_market():
    text = build_review_text_with_price(_market_draft("Futures", side="SHORT"))
    assert "📉 SHORT" in text and "⚡ Futures" in text


def test_fixed_review_card_names_direction_and_market():
    draft = deepcopy(_market_draft("Spot"))
    draft["order_type"] = "LIMIT"
    draft["entry"] = "100"
    del draft[REVIEW_KEY]
    text = build_review_text_with_price(draft)
    assert "📈 LONG" in text and "🪙 Spot" in text
    assert "Futures" not in text
