"""B12 / F-24: target close percentages are bounded at creation/edit validation (offline)."""
import types
from decimal import Decimal

import pytest

from capitalguard.application.services.creation_service import CreationService, RecommendationValidationError
from capitalguard.application.services.trade_service import TradeService
from capitalguard.domain.value_objects import Targets, close_percent_total_is_valid
from capitalguard.interfaces.telegram import conversation_handlers, management_handlers

MSG = "Targets close percentages must total at most 100."
E, SL = Decimal("100"), Decimal("90")


def _t(*pcts):
    return [{"price": Decimal(110 + 10 * i), "close_percent": p} for i, p in enumerate(pcts)]


def _creation():
    return CreationService(repo=types.SimpleNamespace(), notifier=types.SimpleNamespace(),
                           market_data_service=types.SimpleNamespace(), price_service=types.SimpleNamespace(),
                           dedup_service=types.SimpleNamespace())


def _trade():
    return TradeService.__new__(TradeService)


@pytest.mark.parametrize("pcts,ok", [((80, 80), False), ((100,), True), ((50, 50), True), ((60, 41), False),
                                     ((0, 0), True), ((100, 0), True), ((-1, 50), False), ((101,), False),
                                     ((float("nan"), 10), False), ((float("inf"),), False)])
def test_helper_boundaries(pcts, ok):
    assert close_percent_total_is_valid(_t(*pcts)) is ok


def test_shorthand_targets_without_close_percent_are_valid():
    assert close_percent_total_is_valid([{"price": 1}, 2, 3]) is True


def test_creation_rejects_total_over_100_and_accepts_exactly_100():
    svc = _creation()
    with pytest.raises(RecommendationValidationError) as exc:
        svc._validate_recommendation_data("LONG", E, SL, _t(80, 80))
    assert str(exc.value) == MSG
    svc._validate_recommendation_data("LONG", E, SL, _t(50, 50))


def test_trade_service_validator_rejects_total_over_100_and_accepts_exactly_100():
    svc = _trade()
    with pytest.raises(ValueError) as exc:
        svc._validate_recommendation_data("LONG", E, SL, _t(80, 80))
    assert str(exc.value) == MSG
    svc._validate_recommendation_data("LONG", E, SL, _t(50, 50))


def test_message_is_user_visible_not_generic_in_both_handler_allowlists():
    assert MSG in conversation_handlers._SAFE_PRICES_ERRORS
    assert MSG in management_handlers._SAFE_VALIDATION_MESSAGES


def test_stored_legacy_rows_over_100_still_load():
    # Reads must never raise: the check lives in creation/edit validation, not in the value object.
    assert len(Targets(_t(80, 80)).values) == 2


# ---- the Telegram edit-targets path (LifecycleService.update_targets_for_user_async) ----
import asyncio as _asyncio
from decimal import Decimal as _D
from unittest.mock import MagicMock as _MM

from capitalguard.application.services.lifecycle_service import LifecycleService as _LS
from capitalguard.domain.entities import RecommendationStatus as _RS


def _life_with(targets):
    repo = _MM()
    rec = _MM()
    rec.id, rec.status, rec.side = 5, _RS.ACTIVE, "LONG"
    rec.entry, rec.stop_loss, rec.targets = _D("100"), _D("95"), targets
    repo.get_for_update.return_value = rec
    return _LS(repo=repo, notifier=_MM()), rec


def test_edit_targets_rejects_total_over_100_and_writes_nothing():
    life, rec = _life_with([{"price": "110", "close_percent": 100}])
    before = rec.targets
    s = _MM()
    with pytest.raises(ValueError) as ei:
        _asyncio.run(life.update_targets_for_user_async(5, None, [{"price": "110", "close_percent": 80}, {"price": "120", "close_percent": 80}], s))
    assert str(ei.value) == "Invalid Targets: Targets close percentages must total at most 100."
    assert rec.targets is before
    s.add.assert_not_called()


def test_edit_guard_does_not_touch_sl_or_breakeven_over_legacy_stored_targets():
    from capitalguard.application.services.lifecycle_service import _validate_recommendation_data
    legacy = [{"price": _D("110"), "close_percent": 80}, {"price": _D("120"), "close_percent": 80}]
    _validate_recommendation_data("LONG", _D("100"), _D("95"), legacy)
    _validate_recommendation_data("LONG", _D("100"), _D("100"), legacy, is_breakeven_move=True)
