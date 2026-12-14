"""Offline input boundary for raw individual fills, not a registered market provider.

This contract rejects packets that discarded ID/time/price precision. The
configured reader must authenticate each packet, the market and symbol, the
timestamp unit, coverage, and the independent horizon. Parsing is not that proof.
"""
from collections.abc import Iterable, Mapping
from decimal import Decimal
import re

from capitalguard.application.services.native_stage_b_recovery import (
    StageBPoint, StageBSeries, verify_stage_b_continuity,
)

# Deliberately distinct from the Core aggTrade streams and from each other.
_TRADE_SOURCES = {'Spot': 'binance-spot-individual-trade', 'Futures': 'binance-um-individual-trade'}
_ID = re.compile(r'0|[1-9][0-9]{0,18}')
_PRICE = re.compile(r'(?:0|[1-9][0-9]{0,19})(?:\.[0-9]{1,24})?')


def _unsigned_token(value: object) -> int | None:
    if type(value) is int:
        return value if 0 <= value < 10**19 else None
    if type(value) is str and _ID.fullmatch(value):
        return int(value)
    return None


def _supports_exact_individual_series(series: StageBSeries) -> bool:
    if (not isinstance(series, StageBSeries) or type(series.market) is not str
            or type(series.source) is not str or type(series.symbol) is not str or not series.symbol.strip()
            or series.price_type != 'TRADE' or type(series.generation) is not int or series.generation < 0):
        return False
    source = _TRADE_SOURCES.get(series.market)
    return source is not None and series.source == source


def parse_stage_b_trade(*, series: StageBSeries, row: Mapping) -> StageBPoint | None:
    """Accept only the individual-fill envelope, with original decimal text and ms.

    No normalization can convert a compressed/window packet or silently coerce
    a timestamp in another unit. The adapter is intentionally not wired.
    """
    if (not _supports_exact_individual_series(series) or not isinstance(row, Mapping)
            or set(row) != {'kind', 'source', 'market', 'symbol', 'id', 'venue_time', 'time_unit', 'price'}
            or row['kind'] != 'INDIVIDUAL_TRADE' or row['time_unit'] != 'ms'
            or (row['source'], row['market'], row['symbol']) != (series.source, series.market, series.symbol)):
        return None
    sequence = _unsigned_token(row['id'])
    ms = _unsigned_token(row['venue_time'])
    raw_price = row['price']
    if (sequence is None or ms is None or ms <= 0 or type(raw_price) is not str
            or not _PRICE.fullmatch(raw_price)):
        return None
    price = Decimal(raw_price)
    return StageBPoint(series, sequence, price, ms) if price > 0 else None


def admit_stage_b_trade_interval(*, series: StageBSeries, eligible_at_ms: int, after: int,
                                 through: int, rows: Iterable[Mapping]) -> tuple[StageBPoint, ...] | None:
    """Check the caller's interval without filling gaps or attesting coverage.

    Even a structurally empty interval cannot prove provider coverage.
    """
    if not _supports_exact_individual_series(series):
        return None
    parsed = []
    for row in rows:
        point = parse_stage_b_trade(series=series, row=row)
        if point is None:
            return None
        parsed.append(point)
    result = verify_stage_b_continuity(series=series, eligible_at_ms=eligible_at_ms,
                                       after=after, through=through, points=tuple(parsed))
    return None if result is None else result.points
