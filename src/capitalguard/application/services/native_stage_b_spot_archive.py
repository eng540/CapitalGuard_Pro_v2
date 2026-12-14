"""Offline integrity re-verification of committed Spot evidence against the daily archive.

The venue publishes raw per-day trade files (from its historicalTrades route)
with microsecond times and a SHA-256 checksum. This module digests the exact
archive bytes it parses, binds them to the recorded checksum and the persisted
recommendation identity, and re-checks what the native writer already
committed: the stored cut, the checkpoint, and, when present, both stored
prefix digests reproduced through their horizons. It cannot establish
acceptance order, recover a live gap before the file exists, or stand in for
the original same-stream proof; a replaced, short or mismatched file is a
HOLD, never a substitution. Prices compare through the writer's canonical
Decimal normalization, so venue rendering differences (trailing zeros) are not
a contradiction, while any numeric difference is.
"""
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal, InvalidOperation
import hashlib
import io
import json
import re
import tempfile
import zipfile
import zlib

from capitalguard.application.services.native_stage_b_input import parse_stage_b_trade
from capitalguard.application.services.native_stage_b_recovery import (
    StageBPoint, StageBSeries, stage_b_eligibility_limits,
)
from capitalguard.application.services.native_stage_b_spot import SpotEvidenceAnchor

_SHA256 = re.compile(r'[0-9a-f]{64}')


@dataclass(frozen=True)
class SpotArchiveIdentity:
    symbol: str
    day: date
    sha256: str  # recorded at first verification; a later replaced file must not pass


@dataclass(frozen=True)
class SpotArchiveVerification:
    archive: SpotArchiveIdentity
    scope: str  # 'prefix-digests' when both stored digests were reproduced, else 'endpoints'
    verified_committed: int  # unique committed endpoints
    first_sequence: int
    last_sequence: int


def _canonical_price(price: Decimal) -> str:
    """The writer's numeric normalization, including redundant venue trailing zeros."""
    text = format(price, 'f')
    return text.rstrip('0').rstrip('.') if '.' in text else text


def _point_record(point: StageBPoint) -> dict:
    record = {'sequence': point.sequence, 'venue_ts_ms': point.venue_ts_ms,
              'price': _canonical_price(point.price)}
    if point.venue_ts_us is not None:
        record['venue_ts_us'] = point.venue_ts_us
    return record


def _prefix_digest(points: tuple[StageBPoint, ...]) -> str:
    digest = hashlib.sha256()
    for point in points:
        digest.update(json.dumps(_point_record(point), sort_keys=True, separators=(',', ':')).encode())
    return digest.hexdigest()


def _record_point(series: StageBSeries, record) -> tuple[StageBPoint, str] | None:
    if not isinstance(record, dict) or set(record) - {'sequence', 'venue_ts_ms', 'venue_ts_us', 'price'}:
        return None
    sequence, ms, us, price = record.get('sequence'), record.get('venue_ts_ms'), record.get('venue_ts_us'), record.get('price')
    if type(us) is not int or type(price) is not str:
        return None
    point = parse_stage_b_trade(series=series, row=dict(kind='INDIVIDUAL_TRADE', source=series.source,
                                                        market=series.market, symbol=series.symbol,
                                                        id=sequence, venue_time=ms, time_unit='ms', price=price))
    if point is None or us < ms * 1000 or us >= (ms + 1) * 1000 or _canonical_price(point.price) != price:
        return None
    return replace(point, venue_ts_us=us), price


def committed_points_from_progress(series: StageBSeries, anchor: SpotEvidenceAnchor,
                                   progress) -> tuple[tuple[StageBPoint, str], ...] | None:
    """Extract and bind the writer-committed cut/checkpoint to the persisted identity."""
    if not isinstance(progress, dict) or 'checkpoint' not in progress or not isinstance(progress.get('cut'), dict):
        return None
    cut = progress['cut']
    limits = stage_b_eligibility_limits(anchor.eligible_at)
    series_record = cut.get('series')
    if (limits is None or cut.get('version') != 1 or cut.get('recommendation_id') != anchor.item_id
            or cut.get('revision') != anchor.revision or cut.get('eligible_at_ms') != limits[1]
            or not isinstance(series_record, dict)
            or (series_record.get('source'), series_record.get('market'), series_record.get('symbol'),
                series_record.get('price_type'), series_record.get('generation'))
            != (series.source, series.market, series.symbol, series.price_type, series.generation)):
        return None
    prior = _record_point(series, cut.get('prior'))
    first = _record_point(series, cut.get('first_eligible'))
    # The original writer invariants: the stored cut brackets its own durable
    # time (prior below the floor millisecond, first at or above the ceiling),
    # and horizons only move forward with the consumed checkpoint.
    if (prior is None or first is None or first[0].sequence != prior[0].sequence + 1
            or not 0 < prior[0].venue_ts_ms < limits[0] or first[0].venue_ts_ms < limits[1]):
        return None
    if progress['checkpoint'] is None:
        return (prior, first)
    committed = _record_point(series, progress['checkpoint'])
    if committed is None or committed[0].sequence < first[0].sequence:
        return None
    return (prior, first, committed)


def parse_archive_row(series: StageBSeries, columns) -> StageBPoint | None:
    """One raw seven-column trades line: id,price,qty,quoteQty,time_us,isBuyerMaker,isBestMatch."""
    if not isinstance(columns, (tuple, list)) or len(columns) != 7 or any(type(c) is not str for c in columns):
        return None
    trade_id, price, qty, quote, time_us, maker, best = columns
    if maker not in ('True', 'False') or best not in ('True', 'False'):
        return None
    try:
        quantities = (Decimal(qty), Decimal(quote))
    except InvalidOperation:
        return None
    if any(not q.is_finite() or q <= 0 for q in quantities):
        return None
    us = int(time_us) if re.fullmatch(r'[0-9]{16}', time_us) else None  # 13-digit ms is a unit error, not a parse
    if us is None or not 10**15 <= us < 10**17:
        return None
    point = parse_stage_b_trade(series=series, row=dict(kind='INDIVIDUAL_TRADE', source=series.source,
                                                        market=series.market, symbol=series.symbol,
                                                        id=trade_id, venue_time=us // 1000, time_unit='ms', price=price))
    return None if point is None else replace(point, venue_ts_us=us)


def _validate_horizons(progress, committed) -> dict | None:
    endpoints = {p.sequence: (p, text) for p, text in committed}
    horizons = {}
    for name, through_key, digest_key in (('bound', 'bound_through', 'bound_prefix_sha256'),
                                          ('verified', 'verified_through', 'verified_prefix_sha256')):
        through, digest = progress.get(through_key), progress.get(digest_key)
        if through is None and digest is None:
            continue
        if (type(through) is not int or through < committed[1][0].sequence
                or type(digest) is not str or not _SHA256.fullmatch(digest)):
            return None
        horizons[name] = (through, digest)
    if ('bound' in horizons and 'verified' in horizons
            and not horizons['bound'][0] <= horizons['verified'][0]):
        return None
    if 'verified' in horizons:
        # The writer only records a verified horizon together with a checkpoint.
        if progress['checkpoint'] is None:
            return None
        consumed = committed[-1][0].sequence
        if not committed[1][0].sequence <= consumed <= horizons['verified'][0]:
            return None
    return {'endpoints': endpoints, 'horizons': horizons, 'exclusive_cut': committed[0][0].sequence,
            'first_seq': min(endpoints), 'last_seq': max(endpoints)}


_MAX_LINE_BYTES = 4096
_CHUNK_BYTES = 65536


def _verify_rows(rows, series, archive, progress, plan, start_us):
    endpoints, horizons = plan['endpoints'], plan['horizons']
    lo = plan['first_seq']
    hi = max([plan['last_seq'], *(through for through, _ in horizons.values())])
    hashes = {name: hashlib.sha256() for name in horizons}
    next_id = lo
    prev_id, prev_us = -1, -1
    while True:
        raw = rows.readline(_MAX_LINE_BYTES + 1)
        if not raw:
            break
        if len(raw) > _MAX_LINE_BYTES:
            return None
        point = parse_archive_row(series, raw.decode('utf-8').rstrip('\r\n').split(','))
        if point is None:
            return None
        seq, us = point.sequence, point.venue_ts_us
        if seq <= prev_id or us < prev_us or not start_us <= us < start_us + 86_400_000_000:
            return None
        prev_id, prev_us = seq, us
        if not lo <= seq <= hi:
            continue
        if seq != next_id:
            return None
        next_id += 1
        record = _point_record(point)
        if seq in endpoints and record != _point_record(endpoints[seq][0]):
            return None
        if seq > plan['exclusive_cut']:
            token = json.dumps(record, sort_keys=True, separators=(',', ':')).encode()
            for name, (through, _) in horizons.items():
                if seq <= through:
                    hashes[name].update(token)
    if next_id != hi + 1 or any(hashes[name].hexdigest() != value for name, (_, value) in horizons.items()):
        return None
    scope = ('prefix-digests' if 'bound' in horizons
             and (progress['checkpoint'] is None or 'verified' in horizons) else 'endpoints')
    return SpotArchiveVerification(archive, scope, len(endpoints), lo, plan['last_seq'])


def _context(anchor, progress, archive, expected_sha256):
    if (not isinstance(anchor, SpotEvidenceAnchor) or anchor.market != 'Spot'
            or anchor.handoff_complete is not True or type(anchor.generation) is not int
            or type(anchor.symbol) is not str or not re.fullmatch(r'[A-Z0-9]+', anchor.symbol)
            or not isinstance(archive, SpotArchiveIdentity) or archive.symbol != anchor.symbol
            or type(archive.day) is not date or type(archive.sha256) is not str
            or not _SHA256.fullmatch(archive.sha256) or type(expected_sha256) is not str
            or archive.sha256 != expected_sha256):
        return None
    series = StageBSeries('binance-spot-individual-trade', 'Spot', anchor.symbol, 'TRADE', anchor.generation)
    committed = committed_points_from_progress(series, anchor, progress)
    if committed is None:
        return None
    start_us = (archive.day - date(1970, 1, 1)).days * 86_400_000_000
    if any(not start_us <= point.venue_ts_us < start_us + 86_400_000_000 for point, _text in committed):
        return None
    plan = _validate_horizons(progress, committed)
    return (series, plan, start_us) if plan is not None else None


def verify_spot_archive_stream(*, anchor: SpotEvidenceAnchor, progress, archive: SpotArchiveIdentity,
                               expected_sha256: str, stream) -> SpotArchiveVerification | None:
    """Offline verification pinned to the venue's original daily ZIP SHA-256.

    Hash the full compressed file into a private disk snapshot, then read only
    its expected member. Parsing and prefix hashing retain no trade history.
    Even a mutable input cannot change the bytes between hashing and parsing.
    """
    ctx = _context(anchor, progress, archive, expected_sha256)
    if ctx is None:
        return None
    series, plan, start_us = ctx
    try:
        with tempfile.TemporaryFile() as snapshot:
            digest = hashlib.sha256()
            while True:
                chunk = stream.read(_CHUNK_BYTES)
                if type(chunk) is not bytes or len(chunk) > _CHUNK_BYTES:
                    return None
                if not chunk:
                    break
                digest.update(chunk)
                snapshot.write(chunk)
            if digest.hexdigest() != archive.sha256:
                return None
            snapshot.seek(0)
            with zipfile.ZipFile(snapshot) as z:
                member = f'{archive.symbol}-trades-{archive.day.isoformat()}.csv'
                if z.namelist() != [member]:
                    return None
                with z.open(member) as rows:
                    return _verify_rows(rows, series, archive, progress, plan, start_us)
    except (AttributeError, ValueError, OSError, EOFError, RuntimeError, zipfile.BadZipFile, zlib.error):
        return None


def verify_spot_archive_replay(*, anchor: SpotEvidenceAnchor, progress, archive: SpotArchiveIdentity,
                               expected_sha256: str, content: bytes) -> SpotArchiveVerification | None:
    """Check a CSV byte fixture; this cannot attest the original venue ZIP."""
    ctx = _context(anchor, progress, archive, expected_sha256)
    if ctx is None or type(content) is not bytes or hashlib.sha256(content).hexdigest() != archive.sha256:
        return None
    series, plan, start_us = ctx
    try:
        return _verify_rows(io.BytesIO(content), series, archive, progress, plan, start_us)
    except UnicodeDecodeError:
        return None
