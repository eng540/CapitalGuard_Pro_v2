"""Decode a Binance daily aggTrade observation; never issue an evidence claim."""
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from enum import Enum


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
    if len(row) != (8 if market is ArchiveMarket.SPOT else 7):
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
    day_start = (utc_day - date(1970, 1, 1)).days * 86_400_000_000
    if not day_start <= stamp < day_start + 86_400_000_000:
        raise ValueError('Archive timestamp outside declared UTC day or wrong time unit')
    return ArchiveObservation(market, utc_day, aggregate_id, first, last, stamp, price)


def partition_utc_days(start_us: int, end_us_exclusive: int) -> tuple[date, ...]:
    """Plan daily archive files for a bounded, half-open UTC query only."""
    from datetime import timedelta

    if (type(start_us) is not int or type(end_us_exclusive) is not int
            or not 0 <= start_us < end_us_exclusive or end_us_exclusive - start_us > 60_000_000):
        raise ValueError('Expected a nonempty bounded minute in UTC microseconds')
    day_us = 86_400_000_000
    first = start_us // day_us
    last = (end_us_exclusive - 1) // day_us
    epoch = date(1970, 1, 1)
    return tuple(epoch + timedelta(days=ordinal) for ordinal in range(first, last + 1))
