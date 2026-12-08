"""Owner order: after the historical simulation, a CLOSED recommendation is a finished result (no Follow); an OPEN one offers Follow."""
import inspect

import pytest

from capitalguard.interfaces.telegram import historical_forwarding_handler as hfh


@pytest.mark.parametrize("item", [
    {"replay_status": "COMPLETED", "lifecycle_status": "PENDING_ORDER"},      # the run reached now, the entry was never hit
    {"replay_status": "COMPLETED", "lifecycle_status": "ACTIVE_POSITION"},    # in position, targets left
    {"replay_status": "ACTIVE"}, {"replay_status": "PENDING_ORDER"},          # no lifecycle yet: the status names it
])
def test_an_open_simulation_offers_follow(item):
    assert hfh._follow_allowed([item]) is True


@pytest.mark.parametrize("item", [
    {"replay_status": "COMPLETED", "lifecycle_status": "CLOSED_STOP"},
    {"replay_status": "COMPLETED", "lifecycle_status": "CLOSED_TARGETS"},
    {"replay_status": "COMPLETED", "lifecycle_status": "CLOSED_UNVERIFIABLE"},
    {"replay_status": "COMPLETED_UNVERIFIABLE"}, {"replay_status": "COMPLETED"},
    {"replay_status": "ACTIVE", "lifecycle_status": "CLOSED_STOP"},          # an explicit lifecycle beats the status
    {"replay_status": "REPLAY_FAILED"}, {"replay_status": "REVIEW_REQUIRED"}, {"replay_status": "REPLAY_PENDING"}, {}, {"replay_status": "NEW_THING"},
])
def test_a_finished_failed_or_unknown_simulation_offers_nothing(item):
    assert hfh._follow_allowed([item]) is False


@pytest.mark.parametrize("items", [[], None, [{"replay_status": "ACTIVE"}, {"replay_status": "ACTIVE"}]])
def test_only_a_single_item_card_can_offer_follow(items):
    assert hfh._follow_allowed(items) is False


def test_the_card_offer_is_gated_by_the_simulation_state():
    src = inspect.getsource(hfh)
    i = src.index("watch_offer = _watch_offer_for_single_card(")
    assert "_follow_allowed(progression_items)" in src[i:i + 300]
