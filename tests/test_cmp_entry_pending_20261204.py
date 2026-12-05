import pytest
from capitalguard.application.services.single_truth_extraction import _unpriced_entry_in_text as unpriced

PRICED = ["Entry CMP 1842", "Entry: at market 1842", "Entry CMP (1842)", "Entry 1842", "Entry:\n1842", "Buy limit 1842"]
UNPRICED = ["Entry: CMP", "Entry 2 - CMP", "Entry: right here", "enter at market", "Entry now",
            "Entry 1: 1842\nEntry 2: CMP", "Entry - first leg", "Entry 1: 1842 (50%)\nEntry 2 - CMP (50%)"]


@pytest.mark.parametrize("t", PRICED)
def test_numbered_entry_is_a_pending_order_at_that_price(t):
    assert unpriced(t) is False


@pytest.mark.parametrize("t", UNPRICED)
def test_no_price_stays_honest_unpriced(t):
    assert unpriced(t) is True
