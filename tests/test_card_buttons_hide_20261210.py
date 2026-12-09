"""Owner-authorized product item (2026-12-10, no objection in his window): hide the adoption buttons on a card whose
recommendation passed the 12 h eligibility — the press would be refused anyway (slice A), so hide them up front.
DISMISS always stays; a missing publish time hides nothing, exactly like the watch press."""
from datetime import timedelta

import tests.test_follow_adopts_run_20261208 as fa
from tests.test_follow_adopts_run_20261208 import _fresh_end  # noqa: F401  (autouse: freezes the press clock at fa.NOW0)
from capitalguard.interfaces.telegram import historical_forwarding_handler as h


def _offer(published_age_hours, market="Futures"):
    reading = {"asset": "BTCUSDT", "side": "LONG", "entry": "1", "stop_loss": "0.9", "targets": []}
    if market:
        reading["market"] = market
    return {"reading": reading, "published_at": (fa.NOW0 - timedelta(hours=published_age_hours)).isoformat()}


def test_a_card_older_than_12h_offers_dismiss_only():
    assert h.watch_card_actions(_offer(13)) == ["DISMISS"]
    assert h.watch_card_actions(_offer(13, market=None)) == ["DISMISS"]


def test_a_fresh_card_keeps_its_buttons():
    assert h.watch_card_actions(_offer(11)) == ["WATCH", "PERSONAL", "DISMISS"]
    assert h.watch_card_actions(_offer(11, market=None)) == ["WATCH", "DISMISS"]   # an assumed market never offers PERSONAL


def test_a_missing_publish_time_hides_nothing():
    offer = _offer(11)
    del offer["published_at"]
    assert h.watch_card_actions(offer) == ["WATCH", "PERSONAL", "DISMISS"]


def test_the_boundary_is_exactly_12h():
    just_in = {"reading": {"market": "Futures"}, "published_at": (fa.NOW0 - timedelta(hours=12) + timedelta(seconds=1)).isoformat()}
    just_out = {"reading": {"market": "Futures"}, "published_at": (fa.NOW0 - timedelta(hours=12) - timedelta(seconds=1)).isoformat()}
    assert h.watch_card_actions(just_in) == ["WATCH", "PERSONAL", "DISMISS"]
    assert h.watch_card_actions(just_out) == ["DISMISS"]
