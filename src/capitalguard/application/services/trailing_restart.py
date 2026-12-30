"""Durable scalar trailing provenance. The engine and lifecycle still decide effects."""
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from sqlalchemy import func, select

from capitalguard.infrastructure.db.models import RecommendationEvent


class TrailingRecoveryStale(Exception):
    """The record changed since recovery proved its starting version."""


@dataclass(frozen=True)
class TrailingPoint:
    market: str
    symbol: str
    sequence: int
    venue_ms: int
    price: Decimal

    @classmethod
    def from_payload(cls, payload, key):
        if not isinstance(payload, dict) or payload.get('replay') or payload.get('window') is not None:
            return None
        symbol, market = key.split(':', 1)
        if payload.get('scalar_source_market') != market or market not in ('Spot', 'Futures'):
            return None
        seq, venue_ms = payload.get('agg_id'), payload.get('venue_ts')
        if type(seq) is not int or type(venue_ms) is not int or seq < 0 or venue_ms <= 0:
            return None
        try:
            price = Decimal(str(payload['close']))
            if not price.is_finite() or price <= 0 or any(Decimal(str(payload[k])) != price for k in ('low', 'high')):
                return None
        except (KeyError, InvalidOperation, ValueError, TypeError):
            return None
        return cls(market, symbol, seq, venue_ms, price)

    def record(self):
        return {'market': self.market, 'symbol': self.symbol, 'sequence': self.sequence,
                'venue_ms': self.venue_ms, 'price': str(self.price)}


@dataclass
class TrailingRecoveryFence:
    rec_id: int
    revision: int
    sequence: int

    def check_locked(self, session, rec):
        # LifecycleService holds the existing recommendation row lock here.
        cp = rec.trailing_restart_checkpoint
        point = cp.get('point', {}) if isinstance(cp, dict) else {}
        if (rec.id != self.rec_id or self.revision != latest_event_id(session, rec.id)
                or point.get('sequence') != self.sequence or not rec.profit_stop_active
                or rec.profit_stop_mode != 'TRAILING'):
            raise TrailingRecoveryStale('TERMS_VERSION_CHANGED')


def latest_event_id(session, rec_id):
    return session.scalar(select(func.max(RecommendationEvent.id)).where(
        RecommendationEvent.recommendation_id == rec_id,
        RecommendationEvent.event_type != 'PRIVATE_NOTICE_INTENT'))


def checkpoint_payload(point, state, stop):
    return {'schema': 1, 'point': point.record(), 'highest': state['highest'], 'lowest': state['lowest'],
            'last_trailing_sl': state['last_trailing_sl'], 'stop': str(stop)}


def read_checkpoint(event, resume, market, symbol, current_stop):
    """Use only a point bound to the latest committed lifecycle event."""
    if event is None or event.event_type != 'SL_UPDATED' or not isinstance(event.event_data, dict):
        return None
    data = event.event_data
    try:
        raw = resume['point']
        if (data['mode'] != 'TRAILING' or resume['schema'] != 1 or raw['market'] != market or raw['symbol'] != symbol
                or type(raw['sequence']) is not int or type(raw['venue_ms']) is not int
                or data.get('trailing_resume_seq') != raw['sequence']
                or raw['sequence'] < 0 or raw['venue_ms'] <= 0):
            return None
        price, highest, lowest, stop, candidate = (Decimal(v) for v in
            (raw['price'], resume['highest'], resume['lowest'], resume['stop'], resume['last_trailing_sl']))
        if (not all(v.is_finite() and v > 0 for v in (price, highest, lowest, stop, candidate))
                or lowest > highest or candidate != stop or Decimal(data['new']) != stop
                or stop.quantize(Decimal('0.00000001'), rounding=ROUND_HALF_UP) != current_stop):
            return None
        return TrailingPoint(market, symbol, raw['sequence'], raw['venue_ms'], price), resume
    except (KeyError, InvalidOperation, ValueError, TypeError):
        return None


@dataclass
class TrailingDBPause:
    """Bounded cursor for one symbol/venue while its decision context is unavailable."""
    first: int | None = None
    through: int | None = None
    newest_live: dict | None = None
    market_busy: bool = False
    unsequenced: bool = False
    transport_started: bool = False
    # Replay evidence collected into the cursor (HOLD 19152):
    # TrailingPoint.from_payload rejects replay ticks, so the
    # cursor retains none of their prices -- only that the
    # interval arrived as recovered evidence and was never
    # evaluated. Resume must re-simulate or durably hold it,
    # never settle the frontier over it.
    replay_first: int | None = None
    replay_through: int | None = None
    # Resync episode identity captured when the pause detaches
    # for disposition (HOLD 19204): its deferred clear may only
    # delete state still owned by that episode.
    clear_episode: object = None

    def collect(self, key, payload):
        if isinstance(payload, dict) and payload.get('control'):
            control = payload['control']
            if control == 'resync_start':
                self.market_busy = True
                self.transport_started = True
            elif control in ('resync_done', 'unsubscribed',
                             'resync_gap_unrecovered'):
                self.market_busy = False
                self.transport_started = True
                if control in ('unsubscribed', 'resync_gap_unrecovered'):
                    # The sequence inside an unrecovered gap is
                    # unproved, exactly as after an unsubscribe: the
                    # transport is free again, the cursor is not.
                    self.unsequenced = True
            else:
                self.unsequenced = True  # not a scalar observation
            return
        seq = payload.get('agg_id') if isinstance(payload, dict) else None
        if type(seq) is int and seq >= 0:
            # A collapsed window covers [agg_id - window + 1, agg_id]:
            # the cursor bounds the whole interval, not only its
            # closing id, or re-simulation would start after the
            # window's first ids (HOLD 19152).
            window = payload.get('window')
            start = seq - window + 1 if type(window) is int \
                and window > 0 else seq
            start = max(start, 0)
            self.first = start if self.first is None else min(start, self.first)
            self.through = seq if self.through is None else max(seq, self.through)
            if payload.get('replay'):
                self.replay_first = start if self.replay_first is None \
                    else min(start, self.replay_first)
                self.replay_through = seq if self.replay_through is None \
                    else max(seq, self.replay_through)
        else:
            self.unsequenced = True
        candidate = TrailingPoint.from_payload(payload, key)
        if candidate is not None and (self.newest_live is None or seq >= self.newest_live['agg_id']):
            if self.newest_live is not None and seq == self.newest_live['agg_id'] and candidate != TrailingPoint.from_payload(self.newest_live, key):
                self.unsequenced = True
            self.newest_live = payload
        elif candidate is None and (not isinstance(payload, dict) or not payload.get('replay')):
            self.unsequenced = True
