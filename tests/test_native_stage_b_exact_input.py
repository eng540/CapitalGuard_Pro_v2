from dataclasses import replace
from decimal import Decimal

import pytest

from capitalguard.application.services.native_stage_b_input import (
    admit_stage_b_trade_interval, parse_stage_b_trade,
)
from capitalguard.application.services.native_stage_b_recovery import StageBSeries

SERIES = StageBSeries('binance-spot-individual-trade', 'Spot', 'FIXTUREUSDT', 'TRADE', 3)
BASE = dict(kind='INDIVIDUAL_TRADE', source=SERIES.source, market='Spot', symbol=SERIES.symbol,
            id='9007199254740993', venue_time='1797182130123', time_unit='ms', price='100.000000000000000001')
A = 9007199254740993
T = 1797182130123


def admit(*rows, through=A+1):
    return admit_stage_b_trade_interval(series=SERIES, eligible_at_ms=T, after=A-1, through=through, rows=rows)


def test_exact_id_decimal_and_same_clock_bucket_are_kept_in_sequence_order():
    other = dict(BASE, id=A+1, price='99.999999999999999999')
    points = admit(other, BASE)
    assert [p.sequence for p in points] == [A, A+1]
    assert [p.venue_ts_ms for p in points] == [T, T]
    assert [p.price for p in points] == [Decimal('100.000000000000000001'), Decimal('99.999999999999999999')]


@pytest.mark.parametrize('change', [
    {'kind': 'AGGREGATE_TRADE'}, {'kind': 'WINDOW'}, {'price': 100.0}, {'price': 'NaN'}, {'price': '0'},
    {'price': '1e2'}, {'id': float(A)}, {'id': True}, {'venue_time': float(T)}, {'time_unit': 'us'},
    {'market': 'Futures'}, {'symbol': 'OTHERUSDT'}, {'source': 'binance-spot-aggtrade'}, {'high': '101'},
])
def test_exact_boundary_rejects_lossy_or_cross_scope_rows(change):
    assert parse_stage_b_trade(series=SERIES, row={**BASE, **change}) is None


def test_per_market_individual_envelope_is_never_substituted_for_the_other_market():
    series = replace(SERIES, source='binance-um-individual-trade', market='Futures')
    row = dict(BASE, source=series.source, market=series.market)
    assert parse_stage_b_trade(series=series, row=row).series == series
    assert parse_stage_b_trade(series=SERIES, row=row) is None


def test_horizon_gap_reverse_time_and_conflicting_duplicate_do_not_become_complete():
    assert admit(BASE) is None
    assert admit(BASE, dict(BASE, id=A+2), through=A+2) is None
    assert admit(dict(BASE, venue_time=T+1), dict(BASE, id=A+1)) is None
    assert admit(BASE, dict(BASE, price='100'), dict(BASE, id=A+1)) is None
    assert len(admit(BASE, BASE, dict(BASE, id=A+1))) == 2


@pytest.mark.parametrize('bad_series', [
    replace(SERIES, market='Unsupported', source='unapproved'),
    replace(SERIES, market='Unsupported', source=None),
    replace(SERIES, market=[], source='unapproved'),
    replace(SERIES, source='binance-um-individual-trade'),
    replace(SERIES, source='binance-spot-aggtrade'),
])
def test_unsupported_series_fails_before_parsing_rows_even_for_empty_interval(bad_series):
    assert parse_stage_b_trade(series=bad_series, row=BASE) is None
    assert admit_stage_b_trade_interval(series=bad_series, eligible_at_ms=T, after=A, through=A, rows=()) is None
    checked = []

    def rows():
        checked.append(True)
        yield BASE

    assert admit_stage_b_trade_interval(series=bad_series, eligible_at_ms=T, after=A-1, through=A, rows=rows()) is None
    assert checked == []
