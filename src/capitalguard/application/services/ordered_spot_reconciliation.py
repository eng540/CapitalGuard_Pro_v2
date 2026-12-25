"""Bounded read-only Binance Spot evidence for the existing scalar lifecycle writer.

Daily archives are complete UTC days. This reader does not use current quotes,
OHLC interpolation, truncated REST pages, or Futures as substitutes.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import re
import zipfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import requests

from capitalguard.domain.value_objects import (
    declared_remainder_percent, dust_close_applies, stored_open_after_shares,
)

ARCHIVE_ROOT = 'https://data.binance.vision/data/spot/daily/aggTrades'
MAX_ARCHIVE_BYTES = 55 * 1024 * 1024
MAX_CSV_BYTES = 550 * 1024 * 1024
MAX_DAYS = 5
UTC = timezone.utc
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


class OrderedSpotUnavailable(ValueError):
    pass


@dataclass(frozen=True)
class SpotPrint:
    sequence: int
    observed_at: datetime
    price: Decimal


@dataclass(frozen=True)
class SpotEffect:
    kind: str
    price: Decimal | None
    target: int | None
    trade: SpotPrint
    late_activation: bool = False


@dataclass(frozen=True)
class SpotReplay:
    effects: tuple[SpotEffect, ...]
    archives: tuple[tuple[str, str], ...]
    key: str


class BinanceOrderedSpotArchive:
    @staticmethod
    def _get(url, limit):
        with requests.get(url, stream=True, timeout=(5, 12)) as response:
            if response.status_code != 200:
                raise OrderedSpotUnavailable('ORDERED_SPOT_ARCHIVE_UNAVAILABLE')
            result = bytearray()
            for block in response.iter_content(131072):
                result.extend(block)
                if len(result) > limit:
                    raise OrderedSpotUnavailable('ORDERED_SPOT_ARCHIVE_TOO_LARGE')
            return result

    def daily(self, symbol, day):
        name = f'{symbol}-aggTrades-{day.isoformat()}'
        url = f'{ARCHIVE_ROOT}/{symbol}/{name}.zip'
        checksum = self._get(url + '.CHECKSUM', 512).decode('ascii').split()
        payload = self._get(url, MAX_ARCHIVE_BYTES)
        digest = hashlib.sha256(payload).hexdigest()
        if checksum != [digest, name + '.zip']:
            raise OrderedSpotUnavailable('ORDERED_SPOT_ARCHIVE_CHECKSUM_MISMATCH')
        return url, digest, self._prints(payload, name, day)

    @staticmethod
    def _prints(payload, name, day):
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            infos = archive.infolist()
            if len(infos) != 1 or infos[0].filename != name + '.csv' or infos[0].file_size > MAX_CSV_BYTES:
                raise OrderedSpotUnavailable('ORDERED_SPOT_ARCHIVE_FORMAT')
            with io.TextIOWrapper(archive.open(infos[0]), encoding='ascii', newline='') as raw:
                for fields in csv.reader(raw):
                    if len(fields) != 8:
                        raise OrderedSpotUnavailable('ORDERED_SPOT_ARCHIVE_FORMAT')
                    sequence, price, stamp = fields[0], fields[1], fields[5]
                    if not re.fullmatch(r'[0-9]{1,19}', sequence) or not re.fullmatch(r'[0-9]{16}', stamp):
                        raise OrderedSpotUnavailable('ORDERED_SPOT_ARCHIVE_PRECISION_OR_ID')
                    observed = EPOCH + timedelta(microseconds=int(stamp))
                    price = Decimal(price)
                    if observed.date() != day or not price.is_finite() or price <= 0:
                        raise OrderedSpotUnavailable('ORDERED_SPOT_ARCHIVE_BAD_PRINT')
                    yield SpotPrint(int(sequence), observed, price)


def plan_ordered_spot(alert, trigger, terms, remaining, *, start, end, provider):
    """Return only complete terminal plans, using the shared exact-price scalar rules.

    Never promote an in-flight prefix into state: a terminal proof cannot depend
    on archive days that are missing, and a still-open row stays held for review.
    A trade exactly at eligibility cannot be ordered relative to that boundary.
    """
    from capitalguard.infrastructure.db.models import RecommendationStatusEnum as Status

    symbol = terms.get('asset')
    if (terms.get('market') != 'Spot' or trigger.get('native_order_kind') is not None
            or not isinstance(symbol, str) or not re.fullmatch(r'[A-Z0-9]{2,24}', symbol)):
        raise OrderedSpotUnavailable('ORDERED_SPOT_SCALAR_ONLY')
    if terms.get('profit_stop_active') or terms.get('profit_stop_mode') not in (None, 'NONE'):
        raise OrderedSpotUnavailable('DYNAMIC_PROTECTION_REQUIRES_OWN_EVIDENCE')
    if (start.utcoffset() != timedelta(0) or end.utcoffset() != timedelta(0) or end.time() != datetime.min.time()
            or start >= end or (end.date() - start.date()).days > MAX_DAYS):
        raise OrderedSpotUnavailable('ORDERED_SPOT_WINDOW_OUT_OF_BOUNDS')
    day = start.date()
    work = dict(trigger, processed_events=set(trigger['processed_events']))
    last = None
    _prev_price = None
    has_prior_print = False
    first_evaluation = True
    receipts = []
    effects = []
    while day < end.date():
        url, digest, rows = provider.daily(symbol, day)
        receipts.append((url, digest))
        row_on_day = False
        for trade in rows:
            row_on_day = True
            if (trade.observed_at.date() != day or not trade.price.is_finite() or trade.price <= 0
                    or (last is not None and (trade.sequence != last.sequence + 1 or trade.observed_at < last.observed_at))):
                raise OrderedSpotUnavailable('ORDERED_SPOT_SEQUENCE_GAP')
            last = trade
            if trade.observed_at < start:
                has_prior_print = True
                continue
            if not has_prior_print:
                raise OrderedSpotUnavailable('ORDERED_SPOT_ORIGIN_NOT_BRACKETED')
            if last is not None and trade.sequence > 1:
                work['reference_price'] = _prev_price
            decisions = tuple(alert.recommendation_window_effects(
                work, trade.price, trade.price, trade.price, first_eval=first_evaluation,
            ))
            _prev_price = trade.price
            if trade.observed_at == start:
                if decisions:
                    raise OrderedSpotUnavailable('ORDERED_SPOT_ELIGIBILITY_TIE')
                continue
            first_evaluation = False
            if len(decisions) > 1:
                raise OrderedSpotUnavailable('ORDERED_SPOT_MULTIPLE_LEVELS_ONE_PRINT')
            for kind, price, index, late in decisions:
                effects.append(SpotEffect(kind, price, index, trade, late))
                terminal = kind in ('INVALIDATE', 'STOP')
                if kind == 'ACTIVATE':
                    work['status'] = Status.ACTIVE
                    work['processed_events'].add('ACTIVATED')
                if kind == 'TARGET':
                    work['processed_events'].add(f'TP{index}_HIT')
                    amount = Decimal(terms['targets'][index - 1]['close_percent'])
                    # Legacy policy: terminal state follows the stored
                    # open result of this share, not the raw remainder
                    # (99.999% stores 0.00 and closes; 33.333% x3 stores
                    # 0.01 and stays under its declared intention).
                    _stored = stored_open_after_shares(remaining, [amount])
                    remaining = _stored if _stored is not None else remaining - min(amount, remaining)
                    if dust_close_applies(remaining, terms['targets']) or (index == len(terms['targets'])
                            and terms['exit_strategy'] == 'CLOSE_AT_FINAL_TP'
                            and not (declared_remainder_percent(terms['targets']) or 0) > 0):
                        effects.append(SpotEffect('FINAL_TARGET', price, index, trade))
                        terminal = True
                if terminal:
                    data = [[x.kind, str(x.price), x.target, x.trade.sequence,
                             x.trade.observed_at.isoformat(), str(x.trade.price), x.late_activation] for x in effects]
                    key = hashlib.sha256(json.dumps([start.isoformat(), terms, receipts, data],
                                                     sort_keys=True, separators=(',', ':')).encode()).hexdigest()
                    return SpotReplay(tuple(effects), tuple(receipts), key)
        if not row_on_day:
            raise OrderedSpotUnavailable('ORDERED_SPOT_EMPTY_ARCHIVE_DAY')
        day += timedelta(days=1)
    raise OrderedSpotUnavailable('OPEN_NO_TERMINAL_ORDERED_EVIDENCE')
