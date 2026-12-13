from datetime import date
from decimal import Decimal

import pytest

from capitalguard.domain.native_archive_observation import ArchiveMarket, decode_aggregate_row


DAY = date(2026, 12, 8)
SPOT = '4157759250,47427.88000000,0.00767000,6995196824,6995196839,1796688000004000,True,True'.split(',')
UM = '3609125783,47394.4,0.002,8475872788,8475872788,1796688000000,true'.split(',')


def test_spot_and_usd_m_archive_observations_preserve_exact_time_and_price():
    spot = decode_aggregate_row(SPOT, market=ArchiveMarket.SPOT, utc_day=DAY)
    um = decode_aggregate_row(UM, market=ArchiveMarket.USD_M, utc_day=DAY)
    assert spot.time_us == 1796688000004000 and um.time_us == 1796688000000000
    assert spot.price == Decimal('47427.88000000') and um.price == Decimal('47394.4')
    assert (spot.aggregate_id, spot.first_trade_id, spot.last_trade_id) == (4157759250, 6995196824, 6995196839)
    assert spot.market is not um.market
    assert not hasattr(spot, 'original_cut') and not hasattr(um, 'covered_through')


@pytest.mark.parametrize('row,market,day', [
    (SPOT, ArchiveMarket.USD_M, DAY),
    (UM, ArchiveMarket.SPOT, DAY),
    (SPOT[:5]+['1796688000004']+SPOT[6:], ArchiveMarket.SPOT, DAY),
    (UM[:5]+['1796688000000000']+UM[6:], ArchiveMarket.USD_M, DAY),
    (SPOT, ArchiveMarket.SPOT, date(2026, 12, 9)),
    (SPOT[:1]+['Infinity']+SPOT[2:], ArchiveMarket.SPOT, DAY),
    (UM[:3]+['8475872789']+UM[4:], ArchiveMarket.USD_M, DAY),
])
def test_bad_unit_day_market_or_fields_fail_closed(row, market, day):
    with pytest.raises(ValueError):
        decode_aggregate_row(row, market=market, utc_day=day)


def test_pre_2025_spot_declares_millisecond_archive_shape():
    row = ['1','1.4500','1','2','2','1735603200001','True','True']
    obs = decode_aggregate_row(row, market=ArchiveMarket.SPOT, utc_day=date(2024, 12, 31))
    assert obs.time_us == 1735603200001000


def test_adjacent_usd_m_aggregate_ids_do_not_assert_adjacent_constituents():
    left = '3609129063,47400,1,8475881008,8475881008,1796688042771,true'.split(',')
    right = '3609129064,47400,1,8475881010,8475881011,1796688042831,true'.split(',')
    a,b = [decode_aggregate_row(row, market=ArchiveMarket.USD_M, utc_day=DAY) for row in (left,right)]
    assert b.aggregate_id - a.aggregate_id == 1 and b.first_trade_id - a.last_trade_id == 2


def test_normalizer_checks_the_exact_utc_midnight_boundary():
    prior = '4159186037,47328,1,6999574860,6999574860,1796774399190880,True,True'.split(',')
    after = '4159186038,47328.09000000,1,6999574861,6999574861,1796774400049637,False,True'.split(',')
    next_day = date(2026, 12, 9)
    assert decode_aggregate_row(prior, market=ArchiveMarket.SPOT, utc_day=DAY).time_us == 1796774399190880
    assert decode_aggregate_row(after, market=ArchiveMarket.SPOT, utc_day=next_day).time_us == 1796774400049637
    with pytest.raises(ValueError, match='declared UTC day'):
        decode_aggregate_row(after, market=ArchiveMarket.SPOT, utc_day=DAY)
    midnight = after[:5] + ['1796774400000000'] + after[6:]
    assert decode_aggregate_row(midnight, market=ArchiveMarket.SPOT, utc_day=next_day).time_us == 1796774400000000
    with pytest.raises(ValueError, match='declared UTC day'):
        decode_aggregate_row(midnight, market=ArchiveMarket.SPOT, utc_day=DAY)


def test_bounded_archive_partition_keeps_midnight_endpoint_exclusive():
    from capitalguard.domain.native_archive_observation import partition_utc_days

    midnight = 1796774400000000
    assert partition_utc_days(midnight - 1_000_000, midnight) == (DAY,)
    assert partition_utc_days(midnight - 1_000_000, midnight + 1) == (DAY, date(2026, 12, 9))
    assert partition_utc_days(midnight, midnight + 5000) == (date(2026, 12, 9),)


@pytest.mark.parametrize('start,end', [(8,8), (9,8), (-1,9), (0,60_000_001), (0,10.0)])
def test_unbounded_or_ambiguous_archive_query_does_not_plan_files(start,end):
    from capitalguard.domain.native_archive_observation import partition_utc_days

    with pytest.raises(ValueError):
        partition_utc_days(start,end)


MIDNIGHT = 1796774400000000
NEXT_DAY = date(2026, 12, 9)


def _row(seq, stamp, *, market, price='100'):
    row = [str(seq), price, '1', str(seq * 2), str(seq * 2), str(stamp), 'True']
    return row + ['True'] if market is ArchiveMarket.SPOT else row


@pytest.mark.parametrize('market,unit', [(ArchiveMarket.SPOT, 1), (ArchiveMarket.USD_M, 1000)])
def test_window_preserves_exact_boundaries_and_does_not_fill_missing_ids(market, unit):
    from capitalguard.domain.native_archive_observation import select_archive_window

    def row(seq, stamp):
        return _row(seq, stamp // unit, market=market)

    before, first, midnight, after, excluded = (row(i, MIDNIGHT + offset * unit) for i, offset in
                                                [(1, -2), (2, -1), (4, 0), (7, 1), (8, 2)])
    points = select_archive_window({NEXT_DAY: iter((excluded, after, midnight, after)), DAY: iter((first, before))},
                                   market=market, start_us=MIDNIGHT - unit, end_us_exclusive=MIDNIGHT + 2 * unit)
    assert [(p.aggregate_id, p.time_us) for p in points] == [(2, MIDNIGHT - unit), (4, MIDNIGHT), (7, MIDNIGHT + unit)]


@pytest.mark.parametrize('provided', [{}, {NEXT_DAY: []}, {DAY: []}])
def test_window_requires_inputs_for_both_planned_days_without_claiming_coverage(provided):
    from capitalguard.domain.native_archive_observation import select_archive_window

    args = dict(market=ArchiveMarket.SPOT, start_us=MIDNIGHT - 1, end_us_exclusive=MIDNIGHT + 1)
    with pytest.raises(ValueError, match='exactly the planned'):
        select_archive_window(provided, **args)
    assert select_archive_window({DAY: [], NEXT_DAY: []}, **args) == ()


@pytest.mark.parametrize('reverse', [False, True])
def test_conflicting_aggregate_inside_window_never_selects_one_by_arrival(reverse):
    from capitalguard.domain.native_archive_observation import select_archive_window

    market = ArchiveMarket.SPOT
    rows = [_row(1, MIDNIGHT, market=market), _row(1, MIDNIGHT, market=market, price='101')]
    with pytest.raises(ValueError, match='Conflicting aggregate'):
        select_archive_window({NEXT_DAY: iter(rows[::-1] if reverse else rows)}, market=market,
                              start_us=MIDNIGHT, end_us_exclusive=MIDNIGHT + 1)


def test_bounded_but_unrepresentable_archive_window_fails_cleanly():
    from capitalguard.domain.native_archive_observation import partition_utc_days

    with pytest.raises(ValueError, match='representable UTC days'):
        partition_utc_days(10**40, 10**40 + 1)


@pytest.mark.parametrize('index,value', [(0, True), (3, 2.5), (5, MIDNIGHT), (1, Decimal('100'))])
def test_decoder_does_not_coerce_non_text_fields(index, value):
    market = ArchiveMarket.SPOT
    row = _row(1, MIDNIGHT, market=market)
    row[index] = value
    with pytest.raises(ValueError):
        decode_aggregate_row(row, market=market, utc_day=NEXT_DAY)
