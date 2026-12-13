"""Decode a Binance daily aggTrade observation; never issue an evidence claim."""
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from enum import Enum


_EPOCH = date(1970, 1, 1)
_DAY_US = 86_400_000_000


class ArchiveMarket(str, Enum):
    SPOT = 'SPOT'
    USD_M = 'USD_M'


@dataclass(frozen=True)
class ArchiveObservation:
    market: ArchiveMarket
    archive_utc_day: date
    aggregate_id: int
    first_trade_id: int
    last_trade_id: int
    time_us: int
    price: Decimal


def decode_aggregate_row(row: list[str], *, market: ArchiveMarket, utc_day: date) -> ArchiveObservation:
    """Market and day must come from a separately validated archive path/manifest.

    The row is neither an original cutoff nor evidence of sequence completeness.
    """
    if not isinstance(market, ArchiveMarket) or type(utc_day) is not date:
        raise ValueError('Missing archive market or day')
    if len(row) != (8 if market is ArchiveMarket.SPOT else 7) or any(type(field) is not str for field in row):
        raise ValueError('Unexpected archive row width')
    try:
        aggregate_id, first, last, stamp = (int(row[i]) for i in (0, 3, 4, 5))
        price = Decimal(row[1])
    except (ValueError, TypeError, InvalidOperation) as exc:
        raise ValueError('Invalid archive row') from exc
    if not (aggregate_id >= 0 and 0 <= first <= last and price.is_finite() and price > 0):
        raise ValueError('Invalid archive fields')
    if market is ArchiveMarket.USD_M or utc_day < date(2025, 1, 1):
        stamp *= 1000
    day_start = (utc_day - _EPOCH).days * _DAY_US
    if not day_start <= stamp < day_start + _DAY_US:
        raise ValueError('Archive timestamp outside declared UTC day or wrong time unit')
    return ArchiveObservation(market, utc_day, aggregate_id, first, last, stamp, price)


def partition_utc_days(start_us: int, end_us_exclusive: int) -> tuple[date, ...]:
    """Plan daily archive files for a bounded, half-open UTC query only."""
    if (type(start_us) is not int or type(end_us_exclusive) is not int
            or not 0 <= start_us < end_us_exclusive or end_us_exclusive - start_us > 60_000_000):
        raise ValueError('Expected a nonempty bounded minute in UTC microseconds')
    first = start_us // _DAY_US
    last = (end_us_exclusive - 1) // _DAY_US
    if last > (date.max - _EPOCH).days:
        raise ValueError('Archive window outside representable UTC days')
    return tuple(_EPOCH + timedelta(days=ordinal) for ordinal in range(first, last + 1))


def select_archive_window(
    rows_by_day: dict[date, Iterable[list[str]]],
    *,
    market: ArchiveMarket,
    start_us: int,
    end_us_exclusive: int,
) -> tuple[ArchiveObservation, ...]:
    """Filter decoded rows to the window; never attest coverage or authorize an effect.

    The caller must have already validated the paths/manifests and scoped them
    to a single symbol and market. A day key means an input stream was supplied,
    not that the file is complete. No archive or market requests are made here.
    """
    if not isinstance(market, ArchiveMarket):
        raise ValueError('Missing archive market')
    days = partition_utc_days(start_us, end_us_exclusive)
    if any(type(day) is not date for day in rows_by_day) or rows_by_day.keys() != set(days):
        raise ValueError('Supply exactly the planned UTC day inputs')
    selected: dict[int, ArchiveObservation] = {}
    for day in days:
        for row in rows_by_day[day]:
            point = decode_aggregate_row(row, market=market, utc_day=day)
            if not start_us <= point.time_us < end_us_exclusive:
                continue
            existing = selected.get(point.aggregate_id)
            if existing is not None and existing != point:
                raise ValueError('Conflicting aggregate observation within archive window')
            selected[point.aggregate_id] = point
    # Order explicitly by the observations' time and ID, without filling holes.
    return tuple(sorted(selected.values(), key=lambda point: (point.time_us, point.aggregate_id)))
