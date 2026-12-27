"""Causal point-print evidence for existing ordinary scalar lifecycle events."""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


@dataclass(frozen=True)
class ScalarCrossing:
    market: str | None = None
    symbol: str | None = None
    # Venue stamp (ms epoch) kept raw: this object is built for every live
    # tick but consumed only on a lifecycle event, so the ISO rendering is
    # deferred to observed_at_utc/record() instead of paid per tick. The
    # rendered value is byte-identical to the previous eager isoformat().
    stamp_ms: int | None = None
    agg_trade_id: str | None = None
    source: str | None = None
    missing_reason: str = 'MISSING_POINT_EVIDENCE'

    @property
    def observed_at_utc(self) -> str | None:
        if self.stamp_ms is None:
            return None
        return (_EPOCH + timedelta(milliseconds=self.stamp_ms)).isoformat()

    @classmethod
    def from_stream_point(cls, payload: dict, market: str, symbol: str, low, high, close):
        """Attribute the decision only to an individual print bound to its source market."""
        if payload.get('scalar_source_market') != market or market not in ('Spot', 'Futures'):
            return None
        if payload.get('window') is not None or payload.get('venue_ts_end') is not None or low != high:
            return cls(missing_reason='COLLAPSED_WINDOW')
        stamp, sequence = payload.get('venue_ts'), payload.get('agg_id')
        # 253402300799999 ms is the last stamp _EPOCH + timedelta can
        # represent (9999-12-31T23:59:59.999Z); beyond it the eager
        # construction overflowed and returned the missing-evidence form.
        if (not symbol or close != low or type(stamp) is not int or stamp <= 0
                or stamp > 253402300799999
                or type(sequence) is not int or sequence < 0):
            return cls()
        return cls(market, symbol.upper(), stamp, str(sequence),
                   'ORDERED_REPLAY_AGGTRADE' if payload.get('replay') else 'LIVE_AGGTRADE')

    def record(self) -> dict[str, Any]:
        if self.observed_at_utc is None:
            return {'status': 'UNAVAILABLE', 'reason': self.missing_reason}
        return {'status': 'OBSERVED', 'venue': 'BINANCE', 'market': self.market, 'symbol': self.symbol,
                'observed_at_utc': self.observed_at_utc, 'agg_trade_id': self.agg_trade_id, 'source': self.source}


def scalar_crossing_fields(crossing: ScalarCrossing | None) -> dict:
    return {'venue_crossing': (crossing or ScalarCrossing()).record()}


def scalar_event_clock(event_type: str, data: dict) -> dict | None:
    """Project ordinary automatic crossings without relabeling other owners' clocks."""
    is_effect = (event_type in {'ACTIVATED', 'PARTIAL', 'FINAL_CLOSE'} or
                 (event_type.startswith('TP') and event_type.endswith('_HIT') and event_type[2:-4].isascii() and event_type[2:-4].isdigit()))
    clock = data.get('venue_crossing')
    if not is_effect or (not isinstance(clock, dict) and data.get('mode') != 'AUTO'
                         and data.get('reason') not in {'SL_HIT', 'PROFIT_STOP_HIT', 'TP_HIT', 'AUTO_FINAL', 'PARTIAL_FINAL', 'AUTO_CLOSE_FINAL_TP'}):
        return None
    if data.get('mode') == 'HISTORICAL_REPLAY' or str(data.get('mode', '')).startswith('NATIVE'):
        return None
    reason = clock.get('reason') if isinstance(clock, dict) else None
    unavailable = {'status': 'UNAVAILABLE', 'reason': reason if reason in (
        'MISSING_POINT_EVIDENCE', 'COLLAPSED_WINDOW', 'SOURCE_SCOPE_MISMATCH'
    ) else 'NO_STORED_POINT_EVIDENCE'}
    if isinstance(clock, dict) and clock.get('status') == 'OBSERVED':
        stamp = clock.get('observed_at_utc')
        seq = clock.get('agg_trade_id')
        source = clock.get('source')
        try:
            when = datetime.fromisoformat(stamp)
            if (when.utcoffset() == timedelta(0) and isinstance(seq, str) and seq.isascii() and seq.isdecimal()
                    and source in ('LIVE_AGGTRADE', 'ORDERED_REPLAY_AGGTRADE') and clock.get('venue') == 'BINANCE'
                    and clock.get('market') in ('Spot', 'Futures') and isinstance(clock.get('symbol'), str)):
                return {key: clock[key] for key in ('status', 'venue', 'market', 'symbol', 'observed_at_utc', 'agg_trade_id', 'source')}
        except (TypeError, ValueError):
            return unavailable
    return unavailable


def scalar_notice_time(crossing: ScalarCrossing | None) -> str:
    evidence = (crossing or ScalarCrossing()).record()
    if evidence['status'] == 'UNAVAILABLE':
        return 'وقت العبور غير مثبت'
    suffix = ' · إعادة مرتبة' if evidence['source'] == 'ORDERED_REPLAY_AGGTRADE' else ''
    return f"وقت المكان (UTC): {evidence['observed_at_utc']} · aggTrade {evidence['agg_trade_id']}{suffix}"
