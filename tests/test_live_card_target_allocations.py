from types import SimpleNamespace

from capitalguard.domain.value_objects import Targets
from capitalguard.interfaces.telegram.parsers import parse_targets_list
from capitalguard.interfaces.telegram.ui_texts import _build_targets_block


def _render(tokens):
    targets = parse_targets_list(tokens)
    before = [target['close_percent'] for target in targets]
    text = _build_targets_block(SimpleNamespace(targets=Targets(targets), events=[]))
    assert [target['close_percent'] for target in targets] == before
    return before, text


def test_unallocated_target_and_existing_last_default_are_both_visible():
    allocations, text = _render(['160', '170'])
    assert allocations == [0, 100]
    lines = text.splitlines()
    assert 'TP1:' in lines[1] and 'الحصة 0%' in lines[1]
    assert 'TP2:' in lines[2] and 'الحصة 100%' in lines[2]


def test_explicit_fractional_allocation_is_not_truncated():
    allocations, text = _render(['160@12.5', '170@87.5'])
    assert allocations == [12.5, 87.5]
    assert 'الحصة 12.5%' in text and 'الحصة 87.5%' in text


def test_finer_than_stored_allocations_refused_before_float():
    import pytest
    with pytest.raises(ValueError, match="0.01%"):
        _render(['160@0.0000001', '170@99.9999999'])
