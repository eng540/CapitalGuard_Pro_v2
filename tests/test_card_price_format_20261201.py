from decimal import Decimal as D

import pytest

from capitalguard.interfaces.telegram.ui_texts import _format_price_clean as f


@pytest.mark.parametrize("raw,shown", [
    (D("67123.4"), "67,123.40"),
    (D("67156.9617"), "67,156.9617"),
    (D("1000"), "1,000.00"),
    (D("2.3456"), "2.3456"),
    (D("2.3"), "2.300"),
    (D("0.1"), "0.10000"),
    (D("0.00001234"), "0.00001234"),
    (D("0.00001235"), "0.00001235"),
    (D("0.0000001234"), "0.00000012"),   # beyond storage scale: rounded to 8 places, never scientific
    (D("0.000000123"), "0.00000012"),
    (67123.4, "67,123.40"),
    (0.00001234, "0.00001234"),
    ("2.34677280", "2.3467728"),
    (D("0"), "0.00000"),
])
def test_card_price_plain_decimal_up_to_storage_scale(raw, shown):
    assert f(raw) == shown


def test_entry_and_stop_that_differ_in_storage_never_render_identically():
    for a, b in [("0.00001234", "0.00001235"), ("2.3449", "2.3451"), ("67123.45", "67123.49")]:
        assert f(D(a)) != f(D(b))


@pytest.mark.parametrize("bad", [None, "N/A", "abc", float("nan"), D("Infinity")])
def test_unusable_price_never_raises(bad):
    assert isinstance(f(bad), str)
