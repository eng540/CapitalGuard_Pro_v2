import asyncio
from dataclasses import replace
from datetime import datetime, timezone

import pytest

from capitalguard.application.services.native_stage_b_spot import OfflineSpotEvidenceReader, SpotEvidenceAnchor
from capitalguard.application.services.native_stage_b_spot_source import BoundedSpotEvidenceSource, SpotClockBound

BASE = 1797182130123000
ANCHOR = SpotEvidenceAnchor(4, 'r1', datetime(2026, 12, 13, 17, 15, 30, 123000, tzinfo=timezone.utc),
                            'BTCUSDT', 'Spot', 2, True)
CLOCK = SpotClockBound(4, 'r1', 2, BASE - 50, BASE + 50)
RAW = tuple(dict(id=seq, time=BASE+delta, price=price) for seq, delta, price in (
    (10, -1200, '97.000000000000000001'), (11, 80, '97'), (12, 81, '103'), (13, 82, '104'),
))


def ws(row):
    return dict(e='trade', s='BTCUSDT', t=row['id'], T=row['time'], p=row['price'])


def evaluate(source, page=RAW, anchor=ANCHOR, clock=CLOCK):
    def fetch(symbol, limit):
        assert (symbol, limit) == ('BTCUSDT', 500)
        return page

    reader = OfflineSpotEvidenceReader(load_anchor=lambda _: anchor,
                                       load_batch=lambda a, s: source.snapshot(anchor=a, clock=clock, fetch_recent=fetch))
    return asyncio.run(reader.recover(anchor.item_id, anchor.revision))


def test_snapshotted_stream_head_not_rest_last_row_controls_reconnect_gap():
    source = BoundedSpotEvidenceSource('BTCUSDT', 2)
    assert evaluate(source) is None
    assert source.observe_stream_trade(ws(RAW[0]), generation=2, time_unit='us')
    assert source.observe_stream_trade(ws(RAW[2]), generation=2, time_unit='us')
    result = evaluate(source)
    assert result[2].through == 12
    assert [p.sequence for p in result[3]] == [11, 12]
    assert result[1].original.prior.venue_ts_us == BASE - 1200
    assert str(result[1].original.prior.price) == '97.000000000000000001'


@pytest.mark.parametrize('fault', ['short_page', 'omitted_gap', 'rest_head_price', 'rest_head_us',
                                    'reset', 'generation', 'clock', 'unit', 'contradiction', 'too_many'])
def test_unsupported_transport_proof_never_returns_a_batch(fault):
    source = BoundedSpotEvidenceSource('BTCUSDT', 2)
    assert source.observe_stream_trade(ws(RAW[2]), generation=2, time_unit='us')
    page, anchor, clock = RAW, ANCHOR, CLOCK
    if fault == 'short_page':
        page = RAW[1:]
    elif fault == 'omitted_gap':
        page = (RAW[0], RAW[2])
    elif fault == 'rest_head_price':
        page = (*RAW[:2], dict(RAW[2], price='102'))
    elif fault == 'rest_head_us':
        page = (*RAW[:2], dict(RAW[2], time=BASE + 82))
    elif fault == 'reset':
        source = BoundedSpotEvidenceSource('BTCUSDT', 2)
    elif fault == 'generation':
        anchor = replace(anchor, generation=3)
    elif fault == 'clock':
        clock = replace(clock, revision='other')
    elif fault == 'unit':
        page = tuple(dict(row, time=row['time']//1000) for row in RAW)
    elif fault == 'contradiction':
        assert not source.observe_stream_trade(dict(ws(RAW[2]), p='1'), generation=2, time_unit='us')
        assert not source.observe_stream_trade(ws(RAW[3]), generation=2, time_unit='us')
    else:
        page = RAW * 126
    assert evaluate(source, page, anchor, clock) is None


@pytest.mark.parametrize('change', [dict(price='100'), dict(time=BASE+79)])
def test_rest_cannot_replace_any_observed_stream_trade_with_matching_head(change):
    source = BoundedSpotEvidenceSource('BTCUSDT', 2)
    assert source.observe_stream_trade(ws(RAW[1]), generation=2, time_unit='us')
    assert source.observe_stream_trade(ws(RAW[2]), generation=2, time_unit='us')
    assert evaluate(source, (RAW[0], {**RAW[1], **change}, RAW[2])) is None
    result = evaluate(source)
    assert result[2].through == 12 and [p.sequence for p in result[3]] == [11, 12]


def test_post_acceptance_receipt_does_not_supply_a_clock_bound():
    # This after-commit receipt could equally be a timely post-acceptance trade
    # or a delayed earlier execution. Same IDs and venue timestamps in both.
    source = BoundedSpotEvidenceSource('BTCUSDT', 2)
    assert source.observe_stream_trade(ws(RAW[0]), generation=2, time_unit='us')
    assert source.observe_stream_trade(ws(RAW[1]), generation=2, time_unit='us')
    assert source.observe_stream_trade(ws(RAW[2]), generation=2, time_unit='us')
    assert evaluate(source, clock=None) is None
    assert evaluate(source, clock=replace(CLOCK, latest_us=RAW[1]['time'])) is None
    assert evaluate(source, clock=CLOCK)[2].through == 12


def test_recovery_at_exact_retention_boundary_after_reconnect():
    # After a reconnect the stream keeps only the last 500 observed IDs. The
    # provable window is exactly that retained range; once a cut is committed,
    # the durable checkpoint, not memory, binds anything older.
    source = BoundedSpotEvidenceSource('BTCUSDT', 2)
    streamed = [dict(id=seq, time=(BASE - 302 + seq) if seq <= 250 else (BASE + 51 + seq - 251), price='97')
                for seq in range(1, 503)]
    for row in streamed:
        assert source.observe_stream_trade(ws(row), generation=2, time_unit='us')
    retained = streamed[2:]  # ids 3..502, exactly MAX_PAGE_ROWS
    result = evaluate(source, page=retained)
    assert result[2].through == 502
    assert [p.sequence for p in result[3]][0] == 251
    assert result[1].original.prior.venue_ts_us == BASE - 52
    # A page reaching past the retained window is over the one-page limit.
    assert evaluate(source, page=streamed[1:]) is None
    # Contradiction at the oldest retained row is still caught after eviction.
    altered = [dict(retained[0], price='98'), *retained[1:]]
    assert evaluate(source, page=altered) is None
    # A trade inside the acceptance uncertainty bucket still refuses the batch.
    ambiguous = [dict(row) for row in retained]
    ambiguous[248] = dict(ambiguous[248], time=BASE + 10)  # id 251 into the bracket
    assert evaluate(source, page=ambiguous) is None
