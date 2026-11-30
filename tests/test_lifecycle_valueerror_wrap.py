"""The three lifecycle ValueError wrappers only ever carry fixed validator text, never input values.
Trace: inside each try, ValueError comes only from _validate_recommendation_data, whose constructors
are fixed strings, the constant tolerance and an integer target index; _to_decimal swallows
bad input to 0 instead of raising."""
import asyncio
from decimal import Decimal
from unittest.mock import MagicMock

import pytest

from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.domain.entities import RecommendationStatus

SECRET = "SECRET-bot-token-123456:ABCDEF"


def _life(targets):
    repo = MagicMock()
    rec = MagicMock()
    rec.id = 5
    rec.status = RecommendationStatus.ACTIVE
    rec.side = "LONG"
    rec.entry = Decimal("100")
    rec.stop_loss = Decimal("95")
    rec.targets = targets
    repo.get_for_update.return_value = rec
    return LifecycleService(repo=repo, notifier=MagicMock())


BAD = [{"price": SECRET, "close_percent": 100}]


def _msg(coro):
    with pytest.raises(ValueError) as ei:
        asyncio.run(coro)
    return str(ei.value)


def test_update_sl_wrapper_message_is_fixed_text_only():
    msg = _msg(_life(BAD).update_sl_for_user_async(5, None, Decimal("95"), MagicMock()))
    assert msg == "Invalid SL: Target 1 price invalid."
    assert SECRET not in msg


def test_update_targets_wrapper_message_is_fixed_text_only():
    msg = _msg(_life([]).update_targets_for_user_async(5, None, BAD, MagicMock()))
    assert msg == "Invalid Targets: Target 1 price invalid."
    assert SECRET not in msg


def test_breakeven_wrapper_message_is_fixed_text_only():
    msg = _msg(_life(BAD).move_sl_to_breakeven_async(5, MagicMock()))
    assert msg == "Cannot move to BE: Target 1 price invalid."
    assert SECRET not in msg


def test_wrapper_text_carries_no_numeric_input_either():
    msg = _msg(_life([{"price": "90", "close_percent": 100}]).update_sl_for_user_async(5, None, Decimal("95"), MagicMock()))
    assert msg == "Invalid SL: LONG targets must be > Entry."
