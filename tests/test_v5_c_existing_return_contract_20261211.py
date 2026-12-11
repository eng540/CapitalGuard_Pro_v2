"""Read-only Stage C baseline. Records existing differences, not a proposed new writer."""
from decimal import Decimal as D

import pytest

from capitalguard.application.services import position_returns as exits
from capitalguard.domain import financial_metrics as price


@pytest.mark.parametrize('side,exit_price,expected', [('LONG', '120', '20'), ('SHORT', '80', '20'),
                                                   ('LONG', '90', '-10'), ('SHORT', '110', '-10')])
def test_existing_price_calculators_agree_on_supported_inputs(side, exit_price, expected):
    assert price.price_return_pct('100', exit_price, side, strict=True) == D(expected)
    assert exits.price_return_pct('100', exit_price, side) == D(expected)


@pytest.mark.parametrize('side,exit_price,strict_expected,legacy_expected,weighted_expected', [
    ('LONG', '0', None, D('-100'), None),
    ('LONG', None, None, D('0'), None),
    ('UNKNOWN', '110', None, D('0'), D('10')),
    ('LONG', 'NaN', None, D('0'), None),
])
def test_calculator_replacement_requires_explicit_invalid_input_compatibility(side, exit_price,
                                                                           strict_expected, legacy_expected, weighted_expected):
    assert price.price_return_pct('100', exit_price, side, strict=True) == strict_expected
    assert price.price_return_pct('100', exit_price, side) == legacy_expected
    assert exits.price_return_pct('100', exit_price, side) == weighted_expected


@pytest.mark.parametrize('side,first,final', [('LONG','120','90'), ('SHORT','80','110')])
def test_partial_outcome_separates_weighted_original_size_from_last_exit(side, first, final):
    result = exits.position_result('100', side, [{'price': first, 'pct': '25'}, {'price': final, 'pct': '75'}], '2')
    assert result['weighted_price_return_pct'] == D('-2.5')
    assert result['last_exit_price_return_pct'] == D('-10')
    assert result['weighted_margin_return_pct'] == D('-5')
    assert (result['closed_pct'], result['open_pct']) == (D('100'), D('0'))


def test_unavailable_exit_history_does_not_relabel_stored_return_as_weighted():
    assert exits.position_result('100', 'LONG', None)['basis'] == exits.LEGACY
    actual = exits.close_fields('100', 'LONG', [], '90', '75', current_pnl=D('3.14'))
    assert actual == {'pnl_percentage': D('3.14'), 'last_exit_pnl_percentage': D('-10.0000'),
                      'pnl_basis': exits.INCOMPLETE}


def test_existing_h2_entry_basis_is_not_the_written_level_when_activation_exists():
    assert price.effective_entry({'entry': D('100'), 'entry_activation_price': D('103')}) == D('103')
    assert price.effective_entry({'entry': D('100'), 'entry_activation_price': None}) == D('100')


def test_source_claim_and_historical_simulation_are_not_repriced_or_conflated():
    from capitalguard.application.services.result_views import compare_source_vs_simulation

    claim = {'exit_price': D('109'), 'return_pct': D('12.7'), 'closed_by': 'MANUAL'}
    historical = {'exit_price': D('108'), 'return_pct': D('4.2'), 'closed_by': 'AUTO'}
    before = claim.copy(), historical.copy()
    comparison = compare_source_vs_simulation(claim, historical)
    assert comparison['status'] == 'DIFFERENT'
    assert [item['field'] for item in comparison['differences']] == ['return_pct', 'exit_price', 'closed_by']
    assert (claim, historical) == before
    assert (comparison['source'], comparison['simulation']) == before


@pytest.mark.parametrize('close_pct,expected_basis,expected', [
    ('75', exits.WEIGHTED, D('-2.5000')),
    ('74', exits.INCOMPLETE, D('3.14')),
    ('76', exits.INCOMPLETE, D('3.14')),
])
def test_nonmatching_final_share_retains_stored_result(close_pct, expected_basis, expected):
    from types import SimpleNamespace as NS

    partial = NS(id=19, event_type='TP1_HIT', event_timestamp=None,
                 event_data={'price':'120', 'lifecycle_close_percent':'25'})
    fields = exits.close_fields('100', 'LONG', [partial], '90', close_pct, current_pnl=D('3.14'))
    assert fields['pnl_basis'] == expected_basis
    assert fields['pnl_percentage'] == expected
    assert fields['last_exit_pnl_percentage'] == D('-10.0000')
