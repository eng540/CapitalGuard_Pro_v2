from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal
import hashlib
import json

import pytest

from capitalguard.application.services.native_stage_b_spot import SpotEvidenceAnchor
from capitalguard.application.services.native_stage_b_spot_archive import (
    SpotArchiveIdentity, parse_archive_row, verify_spot_archive_replay,
)
from capitalguard.application.services.native_stage_b_recovery import StageBSeries

BASE = 1797120000000000  # 2026-12-13T00:00:00Z in microseconds
SERIES = StageBSeries('binance-spot-individual-trade', 'Spot', 'BTCUSDT', 'TRADE', 1)
ELIGIBLE_AT = datetime(2026, 12, 13, 0, 0, 0, 2000, tzinfo=timezone.utc)  # limits[1] == BASE // 1000 + 2
ANCHOR = SpotEvidenceAnchor(4, 'r1', ELIGIBLE_AT, 'BTCUSDT', 'Spot', 1, True)


def canon(price):
    text = format(Decimal(price), 'f')
    return text.rstrip('0').rstrip('.') if '.' in text else text


def record(sequence, delta, price):
    us = BASE + delta
    return {'sequence': sequence, 'venue_ts_ms': us // 1000, 'price': canon(price), 'venue_ts_us': us}


def digest_of(records):
    digest = hashlib.sha256()
    for r in records:
        digest.update(json.dumps(r, sort_keys=True, separators=(',', ':')).encode())
    return digest.hexdigest()


def row(rec, price=None):
    return [str(rec['sequence']), price if price is not None else rec['price'],
            '0.001', '0.097', str(rec['venue_ts_us']), 'True', 'True']


PRIOR, FIRST, CHECKPOINT, NEXT = (record(10, 1001, '97'), record(11, 2001, '97'),
                                  record(12, 2002, '103'), record(13, 2003, '97'))
ROWS = [row(PRIOR), row(FIRST), row(CHECKPOINT), row(NEXT)]
SERIES_RECORD = {'source': SERIES.source, 'market': 'Spot', 'symbol': 'BTCUSDT',
                 'price_type': 'TRADE', 'generation': 1}
PROGRESS = {'cut': {'version': 1, 'recommendation_id': 4, 'revision': 'r1',
                    'eligible_at_ms': BASE // 1000 + 2, 'series': SERIES_RECORD,
                    'prior': PRIOR, 'first_eligible': FIRST},
            'bound_through': 12, 'bound_prefix_sha256': digest_of([FIRST, CHECKPOINT]),
            'verified_through': 12, 'verified_prefix_sha256': digest_of([FIRST, CHECKPOINT]),
            'checkpoint': CHECKPOINT}


def content_of(rows):
    return ('\n'.join(','.join(r) for r in rows) + '\n').encode()


CONTENT = content_of(ROWS)
DIGEST = hashlib.sha256(CONTENT).hexdigest()
ARCHIVE = SpotArchiveIdentity('BTCUSDT', date(2026, 12, 13), DIGEST)


def verify(progress=None, content=CONTENT, archive=ARCHIVE, expected=DIGEST, anchor=ANCHOR):
    return verify_spot_archive_replay(anchor=anchor, progress=PROGRESS if progress is None else progress,
                                      archive=archive, expected_sha256=expected, content=content)


def test_archive_replay_reproduces_both_prefix_digests():
    result = verify()
    assert result.scope == 'prefix-digests'
    assert result.verified_committed == 3 and (result.first_sequence, result.last_sequence) == (10, 12)
    shared = {**PROGRESS, 'checkpoint': FIRST, 'bound_through': 11,
              'bound_prefix_sha256': digest_of([FIRST]), 'verified_through': 11,
              'verified_prefix_sha256': digest_of([FIRST])}
    assert verify(progress=shared).verified_committed == 2  # unique endpoints, checkpoint == first_eligible
    pre_activation = {**PROGRESS, 'checkpoint': None}
    del pre_activation['verified_through'], pre_activation['verified_prefix_sha256']
    assert verify(progress=pre_activation).scope == 'prefix-digests'
    no_digests = {'cut': PROGRESS['cut'], 'checkpoint': CHECKPOINT}
    assert verify(progress=no_digests).scope == 'endpoints'


def test_writer_decimal_normalization_not_rendering_drift():
    rendered = dict(PROGRESS, cut={**PROGRESS['cut']})  # archive renders 103 as 103.00
    rows = [row(PRIOR), row(FIRST), row(CHECKPOINT, price='103.00'), row(NEXT)]
    content = content_of(rows)
    digest_rows = [FIRST, dict(CHECKPOINT, price='103')]
    progress = dict(rendered, bound_prefix_sha256=digest_of(digest_rows),
                    verified_prefix_sha256=digest_of(digest_rows))
    archive = SpotArchiveIdentity('BTCUSDT', date(2026, 12, 13), hashlib.sha256(content).hexdigest())
    assert verify(progress=progress, content=content, archive=archive, expected=archive.sha256).scope == 'prefix-digests'


@pytest.mark.parametrize('fault', ['sha_replaced', 'bytes_altered', 'tampered_rows', 'anchor_symbol',
                                   'anchor_market', 'cut_series_symbol', 'wrong_day', 'ms_unit',
                                   'price_value', 'time_us', 'span_gap', 'duplicate_conflict',
                                   'reversed_time', 'six_columns', 'zero_qty', 'bound_digest',
                                   'verified_digest', 'checkpoint_before_cut', 'undecodable_byte'])
def test_archive_replay_holds_on_any_drift(fault):
    progress, rows, anchor, expected = dict(PROGRESS), [list(r) for r in ROWS], ANCHOR, None
    if fault == 'sha_replaced':
        assert verify(expected='b' * 64) is None
        return
    if fault == 'bytes_altered':
        assert verify(content=CONTENT.replace(b'103', b'104', 1)) is None
        return
    if fault == 'undecodable_byte':
        assert verify(content=CONTENT + b'\xff') is None
        return
    if fault == 'tampered_rows':
        content = content_of([row(CHECKPOINT, price='104') if r[0] == '12' else r for r in rows])
        digest = hashlib.sha256(content).hexdigest()
        assert verify(content=content, archive=SpotArchiveIdentity('BTCUSDT', date(2026, 12, 13), digest),
                      expected=digest) is None
        return
    if fault == 'anchor_symbol':
        anchor = replace(anchor, symbol='ETHUSDT')
    elif fault == 'anchor_market':
        anchor = replace(anchor, market='Futures')
    elif fault == 'cut_series_symbol':
        progress['cut'] = {**PROGRESS['cut'], 'series': {**SERIES_RECORD, 'symbol': 'ETHUSDT'}}
    elif fault == 'wrong_day':
        archive = replace(ARCHIVE, day=date(2026, 12, 12))
    elif fault == 'ms_unit':
        for r in rows:
            r[4] = str(int(r[4]) // 1000)
    elif fault == 'price_value':
        rows[2][1] = '104'
    elif fault == 'time_us':
        rows[2][4] = str(int(rows[2][4]) + 1)
    elif fault == 'span_gap':
        del rows[1]
    elif fault == 'duplicate_conflict':
        rows.append(row(record(12, 2002, '104')))
    elif fault == 'reversed_time':
        rows[3][4] = str(int(rows[0][4]) - 1)
    elif fault == 'six_columns':
        rows[0] = rows[0][:6]
    elif fault == 'zero_qty':
        rows[0][2] = '0'
    elif fault == 'bound_digest':
        progress['bound_prefix_sha256'] = digest_of([FIRST])
    elif fault == 'verified_digest':
        progress['verified_prefix_sha256'] = digest_of([FIRST])
    else:
        progress['checkpoint'] = record(9, 500, '97')
    if fault != 'wrong_day':
        content = content_of(rows)
        archive = SpotArchiveIdentity(ARCHIVE.symbol, ARCHIVE.day, hashlib.sha256(content).hexdigest())
        expected = archive.sha256
    else:
        content, expected = CONTENT, DIGEST
    assert verify(progress=progress, content=content, archive=archive, expected=expected,
                  anchor=anchor) is None


def test_archive_row_parser_matches_real_public_file_shape():
    # Shape sampled from the venue's public daily trades file (anonymous GET).
    real = ['7021359355', '47625.37000000', '0.00016000', '7.62005920', '1797120000208555', 'True', 'True']
    point_ = parse_archive_row(SERIES, real)
    assert (point_.sequence, point_.venue_ts_us, str(point_.price)) == (7021359355, 1797120000208555, '47625.37000000')
    assert parse_archive_row(SERIES, [*real[:4], '1797120000208', *real[5:]]) is None  # ms unit


def test_cut_must_match_the_writer_exact_floor_and_ceiling():
    # Acceptance inside a millisecond (rem > 0): floor and ceiling differ.
    anchor = replace(ANCHOR, eligible_at=datetime(2026, 12, 13, 0, 0, 0, 2500, tzinfo=timezone.utc))
    cut = {**PROGRESS['cut'], 'eligible_at_ms': BASE // 1000 + 3}
    # prior at the floor ms is inside the writer's ambiguous bucket: reject.
    ambiguous_prior = {**PRIOR, 'venue_ts_ms': BASE // 1000 + 2, 'venue_ts_us': BASE + 2001}
    rows = [row(ambiguous_prior), *ROWS[1:]]
    content = content_of(rows)
    progress = {**PROGRESS, 'cut': {**cut, 'prior': ambiguous_prior}}
    archive = SpotArchiveIdentity('BTCUSDT', date(2026, 12, 13), hashlib.sha256(content).hexdigest())
    assert verify(progress=progress, content=content, archive=archive, expected=archive.sha256,
                  anchor=anchor) is None
    # A prior strictly below the floor with first at the ceiling is the writer's bracket.
    strict_prior = {**PRIOR, 'venue_ts_ms': BASE // 1000 + 1, 'venue_ts_us': BASE + 1999}
    strict_first = record(11, 3001, '97')
    strict_checkpoint = record(12, 3002, '103')
    strict_next = record(13, 3003, '97')
    rows = [row(strict_prior), row(strict_first), row(strict_checkpoint), row(strict_next)]
    content = content_of(rows)
    progress = {**PROGRESS, 'cut': {**cut, 'prior': strict_prior, 'first_eligible': strict_first},
                'bound_prefix_sha256': digest_of([strict_first, strict_checkpoint]),
                'verified_prefix_sha256': digest_of([strict_first, strict_checkpoint]),
                'checkpoint': strict_checkpoint}
    archive = SpotArchiveIdentity('BTCUSDT', date(2026, 12, 13), hashlib.sha256(content).hexdigest())
    result = verify(progress=progress, content=content, archive=archive, expected=archive.sha256,
                    anchor=anchor)
    assert result is not None and result.scope == 'prefix-digests'


def test_verified_horizon_without_checkpoint_is_refused():
    progress = {**PROGRESS, 'checkpoint': None}
    assert verify(progress=progress) is None


def test_invalid_utf8_holds_even_with_matching_checksum():
    bad = b'\xff\xfe not utf8'
    digest = hashlib.sha256(bad).hexdigest()
    archive = SpotArchiveIdentity('BTCUSDT', date(2026, 12, 13), digest)
    assert verify(content=bad, archive=archive, expected=digest) is None


def _zip_content(content, name='BTCUSDT-trades-2026-12-13.csv'):
    import io
    import zipfile

    output = io.BytesIO()
    with zipfile.ZipFile(output, 'w', compression=zipfile.ZIP_DEFLATED) as zipped:
        zipped.writestr(name, content)
    return output.getvalue()


def test_full_zip_stream_matches_publisher_pin_and_requires_the_entire_file():
    import io

    from capitalguard.application.services.native_stage_b_spot_archive import verify_spot_archive_stream

    class Chunked(io.BytesIO):
        def read(self, size=-1):
            assert 0 < size <= 65536
            return super().read(min(size, 7))

    original = _zip_content(CONTENT.rstrip(b'\n'))
    pinned = hashlib.sha256(original).hexdigest()
    archive = replace(ARCHIVE, sha256=pinned)

    def check(data):
        return verify_spot_archive_stream(anchor=ANCHOR, progress=PROGRESS, archive=archive,
                                          expected_sha256=pinned, stream=Chunked(data))

    result = check(original)
    assert (result.scope, result.verified_committed) == ('prefix-digests', 3)
    assert check(original[:-1]) is None
    assert check(original + b'changed outside all rows') is None
    assert check(CONTENT) is None
    changed_tail = _zip_content(CONTENT.replace(b'13,97,', b'13,98,'))
    assert check(changed_tail) is None  # endpoints and prefix unchanged, ZIP pin is not


@pytest.mark.parametrize('content,member', [
    (CONTENT, 'ETHUSDT-trades-2026-12-13.csv'),
    (CONTENT + b'\xff', 'BTCUSDT-trades-2026-12-13.csv'),
    (CONTENT + b'x' * 4097, 'BTCUSDT-trades-2026-12-13.csv'),
    (CONTENT + b'13,97,0.001,0.097,1797120000002003,True,True\n', 'BTCUSDT-trades-2026-12-13.csv'),
])
def test_pinned_zip_still_requires_expected_member_and_valid_ordered_rows(content, member):
    import io

    from capitalguard.application.services.native_stage_b_spot_archive import verify_spot_archive_stream

    blob = _zip_content(content, name=member)
    pinned = hashlib.sha256(blob).hexdigest()
    assert verify_spot_archive_stream(anchor=ANCHOR, progress=PROGRESS, archive=replace(ARCHIVE, sha256=pinned),
                                      expected_sha256=pinned, stream=io.BytesIO(blob)) is None
