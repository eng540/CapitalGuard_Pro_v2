from decimal import Decimal as D

import pytest

from capitalguard.application.services.lifecycle_service import (
    _breakeven_stop, _format_price, _validate_recommendation_data,
)

TP = [{"price": D("1000000"), "close_percent": 100}]


@pytest.mark.parametrize("entry", ["67123.4", "0.00001234", "2.3456", "0.1", "3000", "0.00000123"])
def test_breakeven_stop_is_stored_scale_and_passes_the_breakeven_validator(entry):
    e = D(entry)
    for side in ("LONG", "SHORT"):
        sl = _breakeven_stop(side, e)
        assert sl == sl.quantize(D("0.00000001")), "must already be at the stored 8-decimal scale"
        tp = [{"price": D("2000000") if side == "LONG" else D("0.000000001"), "close_percent": 100}]
        _validate_recommendation_data(side, e, sl, tp, is_breakeven_move=True)
        # never on the loss side of entry, never beyond the 0.05% buffer
        if side == "LONG":
            assert e <= sl <= e * D("1.0005")
        else:
            assert e * D("0.9995") <= sl <= e


def test_small_price_rounding_goes_toward_entry_not_past_the_buffer():
    # 0.00001234 * 1.0005 = 0.000012346170; stored scale 8 -> 0.00001234 (floor), not 0.00001235
    assert _breakeven_stop("LONG", D("0.00001234")) == D("0.00001234")
    assert _breakeven_stop("SHORT", D("0.00001234")) == D("0.00001234")  # 0.00001233383 ceil


def test_breakeven_uses_side_enum_value_and_string():
    class S:
        value = "SHORT"
    assert _breakeven_stop(S(), D("100")) == D("99.95000000")
    assert _breakeven_stop("long", D("100")) == D("100.05000000")


@pytest.mark.parametrize("raw,shown", [
    ("0.0000001234", "0.0000001234"),
    ("1E+3", "1000"),
    ("0.50000000", "0.5"),
    ("100.00000000", "100"),
    ("67156.9617", "67156.9617"),
])
def test_notice_price_never_uses_scientific_notation(raw, shown):
    assert _format_price(D(raw)) == shown


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_off_grid_entry_is_refused_not_rounded_to_the_loss_side(side):
    # 1.5E-8 is finer than Numeric(20,8): the stop interval holds no 8-place value on the safe side for one side
    e = D("0.000000015")
    try:
        sl = _breakeven_stop(side, e)
    except ValueError as exc:
        assert "not representable" in str(exc)
    else:
        assert (sl >= e) if side == "LONG" else (sl <= e)


def test_long_off_grid_entry_raises_explicitly():
    with pytest.raises(ValueError, match="not representable"):
        _breakeven_stop("LONG", D("0.000000015"))
    with pytest.raises(ValueError, match="not representable"):
        _breakeven_stop("SHORT", D("0.000000025"))


def test_grid_entries_never_hit_the_refusal():
    for e in ["0.00000001", "0.00000002", "0.12345678", "99999999.99999999"]:
        for side in ("LONG", "SHORT"):
            _breakeven_stop(side, D(e))


def test_off_grid_entry_failure_path_is_fixed_message_and_mutates_nothing():
    import asyncio
    from tests.test_breakeven_price_guard import _PS, _rec, _rec_life
    from capitalguard.application.services.lifecycle_service import LifecycleService
    from capitalguard.interfaces.telegram.management_handlers import _user_error_text
    rec = _rec()
    rec.entry = D("0.000000015")
    life, sess, order = _rec_life(_PS(1.0), rec)
    with pytest.raises(ValueError) as e:
        asyncio.run(life.move_sl_to_breakeven_async(1, sess))
    assert str(e.value) == LifecycleService._BE_OFFGRID
    assert rec.stop_loss == D("95") and rec.entry == D("0.000000015")
    sess.add.assert_not_called()
    sess.commit.assert_not_called()
    assert _user_error_text(e.value) == "❌ Error: " + LifecycleService._BE_OFFGRID
    assert "No change was made" in _user_error_text(e.value)
