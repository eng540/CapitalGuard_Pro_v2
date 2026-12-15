"""Read-only evidence checks for recommendation closure. No legacy timestamps are inferred."""
from datetime import timedelta
from decimal import Decimal

from capitalguard.infrastructure.market.market_venue import canonical_market

MINUTE = timedelta(minutes=1)


def verified_closure_window(*, candles, symbol, market, start, end):
    """Validate a whole, venue-specific closed-minute window before staging effects.

    ``start`` is a verified state boundary supplied by the caller, not a
    timestamp inferred from price data. Never round that boundary away: doing so
    can hide a touch in a partially observed first minute. ``end`` is exclusive.
    No prefix is returned after a refusal.
    """
    canonical = canonical_market(market)
    if canonical not in ('Spot', 'Futures') or not symbol:
        return None
    if any(t.utcoffset() != timedelta(0) or t.second or t.microsecond for t in (start, end)):
        return None
    if start >= end:
        return None
    rows = sorted(candles, key=lambda candle: candle.open_time)
    if len(rows) != (end - start) // MINUTE:
        return None
    for index, candle in enumerate(rows):
        if (candle.open_time != start + index * MINUTE or candle.asset.upper() != symbol.upper()
                or canonical_market(candle.market) != canonical):
            return None
        prices = candle.open, candle.high, candle.low, candle.close
        if any(not isinstance(p, Decimal) or not p.is_finite() or p <= 0 for p in prices):
            return None
        if not candle.low <= min(candle.open, candle.close) <= max(candle.open, candle.close) <= candle.high:
            return None
    return tuple(rows)



def verified_market_window(*, candles, symbol, market, start, end, endpoint):
    """Only the named trade-price series qualifies. Never substitute Spot/Futures."""
    from capitalguard.infrastructure.market.binance_client import FUTURES_KLINES, SPOT_KLINES

    canonical = canonical_market(market)
    source = {'Spot': ('BINANCE_SPOT', SPOT_KLINES), 'Futures': ('BINANCE_FUTURES', FUTURES_KLINES)}.get(canonical)
    if source is None or endpoint != source[1]:
        return None
    rows = tuple(candles)
    if any(row.data_source != source[0] for row in rows):
        return None
    return verified_closure_window(candles=rows, symbol=symbol, market=canonical, start=start, end=end)


def terminal_replay_plan(alert, trigger, terms, candles, remaining):
    """Pure planning, shared touch decisions. Preserve existing target/size rules.

    Return no partial plan on ambiguous evidence. Candle windows can prove the
    touch of a written level, not an execution time or a prospective stop fill.
    """
    from capitalguard.infrastructure.db.models import RecommendationStatusEnum as Status

    if terms['profit_stop_active'] or terms['order_type'] == 'STOP_MARKET':
        return None, 'PRICE_PATH_REQUIRES_ORDERED_POINTS'
    work = dict(trigger, processed_events=set(trigger['processed_events']))
    staged = []
    for candle in candles:
        for kind, price, index, _late in alert.recommendation_window_effects(
                work, candle.high, candle.low, candle.close, historical=True):
            if kind == 'AMBIGUOUS':
                return None, 'AMBIGUOUS_INTRACANDLE_ORDER'
            if kind == 'STOP' and candle.low != candle.high:
                # The end price can be later than the stop touch. Do not treat
                # it, the low/high, or the written level as an observed fill.
                return None, 'STOP_OBSERVATION_PRICE_UNPROVEN'
            staged.append((kind, price, index, candle.open_time))
            if kind in ('INVALIDATE', 'STOP'):
                return tuple(staged), None
            if kind == 'ACTIVATE':
                work['status'] = Status.ACTIVE
                work['processed_events'].add('ACTIVATED')
            if kind == 'TARGET':
                work['processed_events'].add(f'TP{index}_HIT')
                amount = Decimal(terms['targets'][index - 1]['close_percent'])
                remaining -= min(amount, remaining)
                if remaining < Decimal('0.1') or (index == len(terms['targets'])
                        and terms['exit_strategy'] == 'CLOSE_AT_FINAL_TP'):
                    staged.append(('FINAL_TARGET', price, index, candle.open_time))
                    return tuple(staged), None
    # This command's only effect is closure. The ordinary live writer still
    # owns open records; a walk without a terminal effect writes nothing.
    return (), None
