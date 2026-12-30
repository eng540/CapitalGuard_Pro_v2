"""Verify continuity of already-bound point observations, with no live caller.

Source approval, original eligibility, any attestation for an empty interval,
and the choice of aggregate versus individual evidence are external to this
module. A contiguous result alone does not authorize a lifecycle effect.
"""
from dataclasses import dataclass
import time
from datetime import datetime, timezone
from decimal import Decimal


def stage_b_eligibility_limits(accepted_at: datetime) -> tuple[int, int] | None:
    """Bounds for floor-quantized venue milliseconds; no claim of clock/source authority.

    Points strictly below the earlier bound can be before acceptance; points
    at or above the later bound can be after it. A point in the intervening
    bucket cannot be ordered from these timestamps and is not a valid bracket.
    """
    if not isinstance(accepted_at, datetime) or accepted_at.utcoffset() is None:
        return None
    delta = accepted_at - datetime(1970, 1, 1, tzinfo=timezone.utc)
    micros = (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds
    if micros < 1000:
        return None
    millis, rem = divmod(micros, 1000)
    return millis, millis + bool(rem)


@dataclass(frozen=True)
class StageBSeries:
    source: str
    market: str
    symbol: str
    price_type: str
    generation: int


@dataclass(frozen=True)
class StageBPoint:
    series: StageBSeries
    sequence: int
    price: Decimal
    venue_ts_ms: int
    venue_ts_us: int | None = None
    first_trade_id: int | None = None
    last_trade_id: int | None = None


@dataclass(frozen=True)
class StageBContinuity:
    points: tuple[StageBPoint, ...]
    predecessor: StageBPoint | None = None


def _point_matches_series(point: StageBPoint, series: StageBSeries) -> bool:
    return (isinstance(point, StageBPoint) and isinstance(point.series, StageBSeries)
            and type(point.series.generation) is int and point.series == series
            and type(point.sequence) is int and point.sequence >= 0
            and type(point.venue_ts_ms) is int and point.venue_ts_ms > 0
            and (point.venue_ts_us is None or (type(point.venue_ts_us) is int
                 and point.venue_ts_us // 1000 == point.venue_ts_ms))
            and isinstance(point.price, Decimal) and point.price.is_finite() and point.price > 0)


def is_native_spot_sequence_fence(point, symbol) -> bool:
    if not isinstance(point, StageBPoint):
        return False
    series = StageBSeries('binance-spot-individual-trade', 'Spot', symbol, 'TRADE', 0)
    return _point_matches_series(point, series) and point.venue_ts_us is not None


def verify_stage_b_continuity(
    *,
    series: StageBSeries,
    eligible_at_ms: int | None,
    after: int,
    through: int,
    points: tuple[StageBPoint, ...],
    checkpoint: StageBPoint | None = None,
) -> StageBContinuity | None:
    """Require every sequence in (after, through] from the bound series.

    The caller supplies the already-validated exclusive cut, time bound (or
    None for the explicit native Spot sequence policy) and,
    on resume, the durable predecessor. The requested interval still includes
    that predecessor and the whole prefix from the cut. On success return only
    the suffix after the checkpoint, plus its separately identified predecessor.
    An empty result is valid for an empty interval, not a missing interval.
    """
    if (not isinstance(series, StageBSeries)
            or any(not isinstance(label, str) or not label.strip()
                   for label in (series.source, series.market, series.symbol, series.price_type))
            or type(series.generation) is not int or series.generation < 0
            or any(type(value) is not int for value in (after, through))
            or (eligible_at_ms is not None and (type(eligible_at_ms) is not int or eligible_at_ms <= 0))
            or (eligible_at_ms is None and (series.source, series.market, series.price_type, series.generation)
                != ('binance-spot-individual-trade', 'Spot', 'TRADE', 0))
            or not 0 <= after <= through):
        return None

    def in_scope(point: StageBPoint) -> bool:
        return (_point_matches_series(point, series) and after < point.sequence <= through
                and (point.venue_ts_us is not None if eligible_at_ms is None else point.venue_ts_ms >= eligible_at_ms))

    if checkpoint is not None and not in_scope(checkpoint):
        return None
    by_sequence: dict[int, StageBPoint] = {}
    for point in points:
        if not in_scope(point):
            return None
        previous = by_sequence.get(point.sequence)
        if previous is not None and previous != point:
            return None
        by_sequence[point.sequence] = point
    # The range checks and cardinality together prove sequence continuity; never
    # materialize a range proportional to the claimed span of an incomplete batch.
    if len(by_sequence) != through - after:
        return None
    ordered = tuple(by_sequence[key] for key in sorted(by_sequence))
    if any((left.venue_ts_ms, left.venue_ts_us or 0) > (right.venue_ts_ms, right.venue_ts_us or 0)
           or (left.venue_ts_us is None) != (right.venue_ts_us is None)
           for left, right in zip(ordered, ordered[1:])):
        return None
    if checkpoint is None:
        return StageBContinuity(ordered)
    if by_sequence.get(checkpoint.sequence) != checkpoint:
        return None
    return StageBContinuity(ordered[checkpoint.sequence - after:], checkpoint)


@dataclass(frozen=True)
class StageBEligibilityBoundary:
    """A structurally verified cut, not proof that the series is authoritative."""

    prior: StageBPoint
    first_eligible: StageBPoint

    @property
    def exclusive_cut(self) -> int:
        return self.prior.sequence


def verify_stage_b_eligibility_boundary(
    *,
    series: StageBSeries,
    eligible_at_ms: int | None,
    prior: StageBPoint,
    first_eligible: StageBPoint,
) -> StageBEligibilityBoundary | None:
    """Bracket the original time bound with adjacent points of one bound series.

    Caller must provide the original durable time and an authoritative series
    whose timestamps and sequence semantics support this check. A missing prior
    point, time tie at the boundary, or skipped point proves no cut. This never
    substitutes a restart checkpoint for the original eligibility evidence.
    """
    if ((eligible_at_ms is not None and (type(eligible_at_ms) is not int or eligible_at_ms <= 0))
            or not isinstance(prior, StageBPoint) or not isinstance(first_eligible, StageBPoint)
            or type(prior.sequence) is not int or type(first_eligible.sequence) is not int
            or type(prior.venue_ts_ms) is not int or type(first_eligible.venue_ts_ms) is not int
            or (eligible_at_ms is not None and not 0 < prior.venue_ts_ms < eligible_at_ms <= first_eligible.venue_ts_ms)
            or (eligible_at_ms is None and not (
                _point_matches_series(prior, series) and _point_matches_series(first_eligible, series)
                and prior.venue_ts_us is not None and first_eligible.venue_ts_us is not None
                and prior.venue_ts_us <= first_eligible.venue_ts_us))
            or (prior.venue_ts_us is None) != (first_eligible.venue_ts_us is None)
            or first_eligible.sequence != prior.sequence + 1):
        return None
    if (not _point_matches_series(prior, series)
            or verify_stage_b_continuity(series=series, eligible_at_ms=eligible_at_ms,
                                         after=prior.sequence, through=first_eligible.sequence,
                                         points=(first_eligible,)) is None):
        return None
    return StageBEligibilityBoundary(prior, first_eligible)


@dataclass(frozen=True)
class StageBStoredAcceptance:
    """Snapshot the caller reads from durable acceptance, not from a retry request."""

    revision: str
    eligible_at_ms: int | None
    series: StageBSeries
    original: StageBEligibilityBoundary


@dataclass(frozen=True)
class StageBRecoveryWindow:
    """Series horizon supplied by the designated evidence owner, not by the batch."""

    revision: str
    eligible_at_ms: int | None
    series: StageBSeries
    through: int


def recover_stage_b_acceptance(
    *,
    stored: StageBStoredAcceptance,
    window: StageBRecoveryWindow,
    points: tuple[StageBPoint, ...],
    checkpoint: StageBPoint | None = None,
) -> StageBContinuity | None:
    """Check the entire original window before emitting a resumed suffix.

    The caller still owns fetching the persisted acceptance under its write
    invariant, authenticating the series/horizon, and choosing its granularity.
    These input dataclasses grant no authority and do not stage any effect.
    """
    if (not isinstance(stored, StageBStoredAcceptance)
            or not isinstance(window, StageBRecoveryWindow)
            or not isinstance(stored.original, StageBEligibilityBoundary)
            or type(stored.revision) is not str or not stored.revision.strip()
            or type(window.revision) is not str or window.revision != stored.revision
            or (window.eligible_at_ms is not None and type(window.eligible_at_ms) is not int)
            or window.eligible_at_ms != stored.eligible_at_ms
            or not isinstance(window.series, StageBSeries) or type(window.series.generation) is not int
            or window.series != stored.series or type(window.through) is not int):
        return None
    bound = verify_stage_b_eligibility_boundary(
        series=stored.series, eligible_at_ms=stored.eligible_at_ms,
        prior=stored.original.prior, first_eligible=stored.original.first_eligible,
    )
    if bound is None or window.through < bound.first_eligible.sequence:
        return None
    ordered = verify_stage_b_continuity(
        series=stored.series, eligible_at_ms=stored.eligible_at_ms, after=bound.exclusive_cut,
        through=window.through, points=points,
    )
    if ordered is None or not ordered.points or ordered.points[0] != bound.first_eligible:
        return None
    if checkpoint is None:
        return ordered
    # Do not let an in-range checkpoint stand in for the first verified point.
    # Full continuity and the exact first point were established above.
    if not _point_matches_series(checkpoint, stored.series):
        return None
    offset = checkpoint.sequence - bound.first_eligible.sequence
    if not 0 <= offset < len(ordered.points) or checkpoint != ordered.points[offset]:
        return None
    return StageBContinuity(ordered.points[offset + 1:], checkpoint)


class BoundedLivePlanEvidence:
    """Passive intake for an already approved set of existing connections.

    This source never creates subscriptions or requests. `bind` must receive
    the durable Core recommendation's qualified acceptance time, not a browser
    time or an arbitrary tick. Lost prefix, discontinuity and pressure hold.
    """
    SOURCES = {'Futures': 'binance-um-futures-aggtrade', 'Spot': 'binance-spot-aggtrade'}
    MAX_PLAN_BINDINGS = 8

    def __init__(self, market, symbol, interval, *, point_limit=4096, bar_limit=8):
        from capitalguard.infrastructure.market.ws_client import _PLAN_INTERVAL_MS

        if (market not in self.SOURCES or not isinstance(symbol, str) or not symbol.isascii()
                or not 5 <= len(symbol) <= 20 or symbol != symbol.upper() or not symbol.isalnum()
                or not isinstance(interval, str) or interval not in _PLAN_INTERVAL_MS
                or not 2 <= point_limit <= 4096 or not 1 <= bar_limit <= 8):
            raise ValueError('Unsupported or excessive plan evidence scope')
        self.key, self.interval = (market, symbol), interval
        self.step = _PLAN_INTERVAL_MS[interval]
        self.point_limit, self.bar_limit = point_limit, bar_limit
        self._points = {}
        self._bars = {}
        self.held_reason = None
        self._accepted = {}
        self._individual_tail = None
        self._sealed = {}  # per plan: immutable stored acceptance plus last durably verified point
        self._writer_turns = {}
        self._recovering = False
        self._live_received = False
        self._held_head_seq = None  # observed head a backfill must reach
        self._attempt_conflict = False
        self._conflict_seqs = set()
        self._attempt_corroborated = set()

    @property
    def retained_tail_seq(self):
        return next(reversed(self._points), None)

    @property
    def accepting_new(self):
        return (self._live_received and not self._recovering
                and self.held_reason is None and len(self._accepted) < self.MAX_PLAN_BINDINGS
                and self._individual_tail is not None and bool(self._points))

    def live_fence(self):
        return next(reversed(self._points.values()), None) if self.accepting_new else None

    def adopt_live_fence(self, item_id, revision, marker, interval_ms):
        if not isinstance(marker, dict) or marker.get('revision') != revision:
            return False
        point = self._points.get(marker.get('sequence'))
        if point is None or marker != self.live_fence_record(revision, point):
            return False  # A restart cannot select a newer cut or reconstruct missing observations.
        following = self._points.get(point.sequence + 1)
        if following is not None and following.venue_ts_ms <= point.venue_ts_ms:
            self.held_reason = 'PLAN_ACCEPTANCE_TIME_TIE'
            return False
        return self.bind(item_id, revision, *self.key, point.venue_ts_ms + 1, interval_ms)

    def rebind_durable(self, item_id, revision, *, eligible_at_ms,
                       interval_ms, prior, first_eligible, checkpoint):
        """Re-attach an activated plan after a process restart from
        its durable fence/checkpoint (reviewer HOLD 2026-12-30
        10:44, blocker 2). The registry starts empty on boot; without
        this the plan never recovers. Seeds exactly the durably
        verified checkpoint point -- no historical prefix is
        invented: points after the checkpoint must still arrive
        contiguously (live or exact backfill from the retained
        tail), and any discontinuity holds as before. ``checkpoint``
        may be None when only the fence/cut was committed; then the
        prior point seeds the tail and the first eligible point must
        be re-proved by contiguous arrival."""
        if item_id in self._accepted:
            return False
        # A discontinuity hold taken before rebind (live points
        # arrived first) does not block seeding the durable tail:
        # held recovery backfills from that tail and only a
        # contiguous resync clears the hold.
        if self.held_reason not in (None, 'PLAN_STREAM_DISCONTINUITY',
                                    'PLAN_INDIVIDUAL_SEQUENCE_GAP',
                                    'PLAN_RECONNECT_PREFIX_UNPROVED'):
            return False
        series = StageBSeries(self.SOURCES[self.key[0]], *self.key,
                              'TRADE', 0)
        for point in (prior, first_eligible, checkpoint):
            if point is not None and not _point_matches_series(
                    point, series):
                return False
        if prior is None:
            return False
        if first_eligible is not None and \
                verify_stage_b_eligibility_boundary(
                    series=series, eligible_at_ms=eligible_at_ms,
                    prior=prior,
                    first_eligible=first_eligible) is None:
            return False
        if checkpoint is not None and (
                first_eligible is None
                or checkpoint.sequence < first_eligible.sequence
                or type(checkpoint.last_trade_id) is not int):
            return False
        if self.held_reason is None:
            if not self.bind(item_id, revision, *self.key,
                             eligible_at_ms, interval_ms):
                return False
        else:
            if len(self._accepted) >= self.MAX_PLAN_BINDINGS:
                return False
            self._accepted[item_id] = (
                revision, self.key, eligible_at_ms, interval_ms)
        stored = StageBStoredAcceptance(
            revision, eligible_at_ms, series,
            StageBEligibilityBoundary(prior, first_eligible)) \
            if first_eligible is not None else None
        seed = checkpoint if checkpoint is not None else prior
        existing = self._points.get(seed.sequence)
        if existing is not None and existing != seed:
            del self._accepted[item_id]
            return False
        # Keep points before the seed (other bindings' witness) and
        # only the contiguous run from the seed onward; a later
        # point past a gap is dropped and must be re-proved by
        # backfill, never mixed in as history.
        kept = {s: p for s, p in sorted(self._points.items())
                if s < seed.sequence}
        seq = seed.sequence
        while True:
            kept[seq] = seed if seq == seed.sequence \
                else self._points[seq]
            seq += 1
            if seq not in self._points:
                break
        self._points = kept
        tail = next(reversed(self._points.values()))
        if type(tail.last_trade_id) is int:
            self._individual_tail = tail.last_trade_id
        if checkpoint is not None:
            self._sealed[item_id] = stored, checkpoint
        return True

    def finish_live(self, item_id, revision):
        binding = self._accepted.get(item_id)
        if binding is not None and binding[0] == revision:
            del self._accepted[item_id]
            self._sealed.pop(item_id, None)
            self._writer_turns.pop(item_id, None)
            self._trim_verified()

    @staticmethod
    def live_fence_record(revision, point):
        return {'revision': revision, 'sequence': point.sequence, 'venue_ts_ms': point.venue_ts_ms,
                'price': str(point.price), 'market': point.series.market, 'symbol': point.series.symbol,
                'source': point.series.source, 'first_trade_id': point.first_trade_id,
                'last_trade_id': point.last_trade_id}

    def bind(self, item_id, revision, market, symbol, eligible_at_ms, interval_ms=None):
        key = market, symbol
        if (key != self.key or self.held_reason is not None or type(item_id) is not int or item_id <= 0
                or not isinstance(revision, str) or not revision or type(eligible_at_ms) is not int or eligible_at_ms <= 0
                or (interval_ms is not None and (type(interval_ms) is not int or interval_ms != self.step))
                or (item_id not in self._accepted and len(self._accepted) >= self.MAX_PLAN_BINDINGS)):
            return False
        binding = revision, key, eligible_at_ms, interval_ms
        if item_id in self._accepted and self._accepted[item_id] != binding:
            return False
        self._accepted[item_id] = binding
        return True

    def observe_point(self, market, payload):
        symbol = payload.get('symbol')
        key = market, symbol
        if key != self.key:
            return
        ctrl = payload.get('control')
        if self.held_reason is not None:
            # Governed recovery only: a resync whose exact replay fills the
            # contiguous sequence from the stored tail (agg sequence and
            # individual trade ids) may clear the hold at resync_done.
            # Anything else stays held, unproved, never guessed.
            if ctrl in {'plan_connection_lost', 'resync_start', 'resync_done'}:
                pass
            elif payload.get('replay') and payload.get('plan_exact_replay') is True and not ctrl:
                pass
            else:
                return
        if ctrl in {'plan_connection_lost', 'resync_start'}:
            self._attempt_conflict = False
            self._attempt_corroborated = set()
            self._recovering = bool(self._points)
            self._live_received = False
            return
        if ctrl == 'resync_done':
            if self._recovering:
                last = next(reversed(self._points), None)
                if payload.get('plan_resync_through') != last or type(last) is not int:
                    if self.held_reason is None:
                        self.held_reason = 'PLAN_RECONNECT_PREFIX_UNPROVED'
                    self._recovering = False
                    return
                self._recovering = False
                if (not self._attempt_conflict
                        and self._conflict_seqs <= self._attempt_corroborated
                        and (self._held_head_seq is None or last >= self._held_head_seq)):
                    # Exact contiguous backfill reached the observed head.
                    self.held_reason = None
                    self._held_head_seq = None
                    self._conflict_seqs = set()
                # else: empty/incomplete resync — hold stays, honestly.
            return
        if (ctrl in {'resync_start', 'unsubscribed', 'plan_connection_lost'}
                or payload.get('window') or payload.get('venue_ts_end') is not None
                or (payload.get('replay') and payload.get('plan_exact_replay') is not True)
                or (self._recovering and not payload.get('replay'))):
            self.held_reason = 'PLAN_STREAM_DISCONTINUITY'
            return  # Neither collapsed windows nor an unsealed reconnection prove order.
        if ctrl:
            return
        rows = self._points
        try:
            exact = payload['plan_price']
            if not isinstance(exact, str):
                raise ValueError('not exact source price')
            price = Decimal(exact)
        except (ArithmeticError, TypeError, ValueError, KeyError):
            self.held_reason = 'PLAN_POINT_PROVENANCE_MISSING'
            return
        series = StageBSeries(self.SOURCES[market], market, symbol, 'TRADE', 0)
        point = StageBPoint(series, payload.get('agg_id'), price, payload.get('venue_ts'),
                            first_trade_id=payload.get('plan_first_trade_id'), last_trade_id=payload.get('plan_last_trade_id'))
        if not _point_matches_series(point, series):
            self.held_reason = 'PLAN_POINT_PROVENANCE_MISSING'
            return
        if point.sequence in rows:
            if rows[point.sequence] != point:
                self.held_reason = 'PLAN_CONFLICTING_POINT'
                self._attempt_conflict = True
                if type(point.sequence) is int:
                    self._conflict_seqs.add(point.sequence)
                    self._held_head_seq = max(point.sequence, self._held_head_seq or 0)
            elif payload.get('replay') and payload.get('plan_exact_replay') is True:
                self._attempt_corroborated.add(point.sequence)
            return
        tail = next(reversed(rows.values()), None)
        if tail and (point.sequence != tail.sequence + 1 or point.venue_ts_ms < tail.venue_ts_ms):
            self.held_reason = 'PLAN_STREAM_DISCONTINUITY'
            if type(point.sequence) is int:
                self._held_head_seq = max(point.sequence, self._held_head_seq or 0)
            return
        if True:
            # Individual trade-id intervals must never overlap or go
            # backwards. A forward jump differs by venue: Spot
            # aggTrade carries every trade, so a jump proves missing
            # evidence and holds. Futures aggTrade omits insurance/ADL
            # classes by design (Binance documented), so a forward
            # jump with a contiguous agg sequence is a natural
            # omission, not a stream gap -- the agg sequence itself
            # (checked above) is the continuity proof, and holding
            # for it suspended untouched plans (BTC weighted plan,
            # 2026-12-30). A real Futures gap still holds via agg
            # discontinuity / reconnect above.
            start, end = point.first_trade_id, point.last_trade_id
            jump = (self._individual_tail is not None
                    and start != self._individual_tail + 1)
            overlap = (self._individual_tail is not None
                       and type(start) is int
                       and start <= self._individual_tail)
            if (type(start) is not int or type(end) is not int
                    or not 0 <= start <= end or overlap
                    or (jump and market != 'Futures')):
                self.held_reason = 'PLAN_INDIVIDUAL_SEQUENCE_GAP'
                if type(point.sequence) is int:
                    self._held_head_seq = max(point.sequence, self._held_head_seq or 0)
                return
            self._individual_tail = end
        if len(rows) >= self.point_limit:
            if self._accepted:
                self.held_reason = 'PLAN_POINT_CAP_REACHED'
                return
            rows.pop(next(iter(rows)))
        rows[point.sequence] = point
        if not payload.get('replay'):
            self._live_received = True

    def observe_candle(self, market, candle):
        from capitalguard.infrastructure.market.ws_client import BinanceFinalKline

        if not isinstance(candle, BinanceFinalKline) or candle.market != market:
            return
        key = market, candle.symbol
        if key != self.key or candle.interval != self.interval or self.held_reason is not None:
            return
        rows = self._bars
        stamp = candle.interval, candle.end_ms
        prior = rows.get(stamp)
        if prior is not None:
            if (prior.open_ms, prior.close) != (candle.open_ms, candle.close):
                self.held_reason = 'PLAN_CONFLICTING_CANDLE'
            return
        if len(rows) >= self.bar_limit:
            if self._accepted:
                self.held_reason = 'PLAN_CANDLE_CAP_REACHED'
                return
            rows.pop(next(iter(rows)))
        rows[stamp] = candle
        return True

    async def recover(self, item_id, revision):
        binding = self._accepted.get(item_id)
        if binding is None or binding[0] != revision or self.held_reason is not None or self._recovering:
            return None
        _, _, eligible, interval_ms = binding
        points = tuple(self._points.values())
        index = next((i for i, point in enumerate(points) if point.venue_ts_ms >= eligible), None)
        if index is None or index == 0:
            return None  # No retained pre-acceptance witness to establish the original cut.
        previous, first = points[index - 1], points[index]
        boundary = verify_stage_b_eligibility_boundary(series=first.series, eligible_at_ms=eligible,
                                                       prior=previous, first_eligible=first)
        if boundary is None:
            return None
        stored = StageBStoredAcceptance(revision, eligible, first.series, boundary)
        window = StageBRecoveryWindow(revision, eligible, first.series, points[-1].sequence)
        bars = tuple(sorted((b for b in self._bars.values() if interval_ms == self.step
                             and eligible < b.end_ms < points[-1].venue_ts_ms), key=lambda b: b.end_ms))
        return item_id, stored, window, points[index:], bars


    def due_for_write(self, item_id, now):
        tail = next(reversed(self._points), None)
        if self.held_reason is not None or self._recovering or tail is None:
            return False
        signature = tail, len(self._bars)
        prior = self._writer_turns.get(item_id)
        if prior is not None and (prior[0] == signature or (now - prior[1] < 1.0 and signature[1] <= prior[0][1])):
            return False
        self._writer_turns[item_id] = signature, now
        return True

    async def recover_slice(self, item_id, revision):
        """Read a bounded suffix from the same owner; older points are replaced only by a committed checkpoint."""
        confirmed = self._sealed.get(item_id)
        if confirmed is None:
            first = await self.recover(item_id, revision)
            return None if first is None else (*first, None)
        stored, checkpoint = confirmed
        binding = self._accepted.get(item_id)
        if (binding is None or revision != stored.revision or self.held_reason is not None or self._recovering
                or self._points.get(checkpoint.sequence) != checkpoint):
            return None
        points = tuple(point for seq, point in self._points.items() if seq >= checkpoint.sequence)
        if len(points) < 2:
            return None
        bars = tuple(sorted((bar for bar in self._bars.values() if binding[3] == self.step
                            and checkpoint.venue_ts_ms < bar.end_ms < points[-1].venue_ts_ms), key=lambda bar: bar.end_ms))
        return item_id, stored, StageBRecoveryWindow(revision, stored.eligible_at_ms, stored.series, points[-1].sequence), points, bars, checkpoint

    def acknowledge_slice(self, item_id, stored, last):
        """Called after the existing recommendation transaction committed this exact point."""
        binding = self._accepted.get(item_id)
        old = self._sealed.get(item_id)
        if (binding is None or binding[0] != stored.revision or self._points.get(last.sequence) != last
                or (old is not None and (old[0] != stored or old[1].sequence >= last.sequence))):
            return False
        self._sealed[item_id] = stored, last
        self._trim_verified()
        return True

    def _trim_verified(self):
        if not self._accepted or any(item_id not in self._sealed for item_id in self._accepted):
            return
        earliest = min(sealed[1].sequence for sealed in self._sealed.values())
        bound_time = self._points[earliest].venue_ts_ms
        for seq in tuple(self._points):
            if seq >= earliest:
                break
            del self._points[seq]
        for stamp, bar in tuple(self._bars.items()):
            if bar.end_ms <= bound_time:
                del self._bars[stamp]


class LivePlanEvidenceRegistry:
    """Bound the existing stream intake by active, committed PLAN scopes, not operator symbols."""
    MAX_SCOPES = 4
    RECOVERY_REARM_SECONDS = 300.0
    MAX_PER_SCOPE = BoundedLivePlanEvidence.MAX_PLAN_BINDINGS

    def __init__(self):
        self._owners = {}
        self._scope_by_id = {}
        self.capped_count = 0
        self._recovery_attempts = {}

    @staticmethod
    def supported(market, interval_ms):
        from capitalguard.infrastructure.market.ws_client import _PLAN_INTERVAL_MS

        # Both venues carry aggTrade with first/last individual trade ids.
        # Futures omits insurance/ADL classes from aggTrade, so ordering is
        # only ever proved while the individual-id intervals stay contiguous;
        # an omission gaps the interval and the plan holds (see observe_point).
        return market in ('Spot', 'Futures') and (interval_ms is None or interval_ms in _PLAN_INTERVAL_MS.values())

    def reconcile(self, triggers, *, spot_feed_available=True, futures_feed_available=True):
        from capitalguard.infrastructure.market.ws_client import _PLAN_INTERVAL_MS

        available_intervals = {ms: name for name, ms in _PLAN_INTERVAL_MS.items()}
        candidates = {}
        for trigger in triggers:
            key = trigger.get('plan_scope')
            if (not isinstance(key, tuple) or len(key) != 3
                    or not self.supported(key[0], key[2])
                    or (key[0] == 'Spot' and not spot_feed_available)
                    or (key[0] == 'Futures' and not futures_feed_available)):
                continue
            candidates.setdefault(key, set()).add(trigger['id'])
        retained = [key for key in self._owners if key in candidates]
        extra = sorted((key for key in candidates if key not in self._owners),
                       key=lambda key: (min(candidates[key]), key[1], key[2] or 0))
        scope_by_id = {}
        owners = {}
        for key in (retained + extra)[:self.MAX_SCOPES]:
            market, symbol, step = key
            owner = self._owners.get(key) or BoundedLivePlanEvidence(market, symbol, available_intervals.get(step, '1m'))
            owners[key] = owner
            ids = sorted(candidates[key], key=lambda item_id: (self._scope_by_id.get(item_id) != key, item_id))
            scope_by_id.update((item_id, key) for item_id in ids[:self.MAX_PER_SCOPE])
        self._owners, self._scope_by_id = owners, scope_by_id
        self.capped_count = sum(len(ids) for ids in candidates.values()) - len(scope_by_id)
        return frozenset((market, symbol, available_intervals[step])
                         for market, symbol, step in owners if step is not None)

    @property
    def watched_symbols(self):
        return frozenset(key[1] for key in self._owners)

    def watched_symbols_for(self, market):
        return frozenset(key[1] for key in self._owners if key[0] == market)

    def held_recovery_requests(self):
        """(market, symbol, retained_tail_seq, step, held_reason) for held
        owners: REST backfill must restart from the owner's retained
        tail, never from a transport cursor that advanced past a
        rejected aggregate.

        Listing a request spends nothing. An attempt is spent only by
        ``note_recovery_accepted`` once the transport confirms a covering
        resync cycle actually started; a refused request (backfill
        already running, retry budget exhausted, cursor already at the
        tail) must never burn the bounded budget, or three refusals
        strand the plan held with no recovery ever attempted."""
        requests = []
        for (market, symbol, step), owner in self._owners.items():
            if owner.held_reason is None or owner.retained_tail_seq is None:
                self._recovery_attempts.pop((market, symbol, step), None)
                continue
            signature = (owner.retained_tail_seq, owner.held_reason)
            prior_signature, attempts, last_at = self._recovery_attempts.get(
                (market, symbol, step), (None, 0, 0.0))
            if prior_signature != signature:
                attempts = 0
            if attempts >= 3:
                # Transient REST/feed failures must not strand a plan
                # forever: the hold stays honest meanwhile, and a fresh
                # bounded budget re-arms after a cooldown (mirroring the
                # transport backfill budget), so a recovered feed can
                # still prove the ordered prefix and activate the plan.
                if time.monotonic() - last_at < self.RECOVERY_REARM_SECONDS:
                    continue
                attempts = 0
                self._recovery_attempts[(market, symbol, step)] = (signature, 0, last_at)
            requests.append((market, symbol, owner.retained_tail_seq,
                             step, owner.held_reason))
        return requests

    def note_recovery_accepted(self, market, symbol, step, tail, held_reason):
        """Spend one bounded recovery attempt for a resync the transport
        accepted. The signature is rechecked so an acceptance for a
        superseded hold never spends the new hold's budget."""
        owner = self._owners.get((market, symbol, step))
        if owner is None or owner.held_reason != held_reason \
                or owner.retained_tail_seq != tail:
            return
        signature = (tail, held_reason)
        prior_signature, attempts, _last_at = self._recovery_attempts.get(
            (market, symbol, step), (None, 0, 0.0))
        if prior_signature != signature:
            attempts = 0
        self._recovery_attempts[(market, symbol, step)] = (
            signature, attempts + 1, time.monotonic())

    def for_item(self, item_id):
        return self._owners.get(self._scope_by_id.get(item_id))

    def observe_point(self, market, payload):
        key = market, payload.get('symbol')
        for scope, owner in self._owners.items():
            if scope[:2] == key:
                owner.observe_point(market, payload)

    def observe_candle(self, market, candle):
        accepted = False
        for scope, owner in self._owners.items():
            if scope[:2] == (market, getattr(candle, 'symbol', None)) and scope[2] is not None:
                accepted = bool(owner.observe_candle(market, candle)) or accepted
        return accepted


def live_plan_trigger(row, *, committed_handoff=False):
    """Create the non-scalar subscription key from a durable reviewed row, not Redis input."""
    from capitalguard.domain.entry_plan import reviewed_plan_terms

    kind = getattr(row, 'native_order_kind', None)
    if kind != 'PLAN' or (getattr(row, 'is_shadow', False) and not committed_handoff):
        return None
    plan = reviewed_plan_terms(kind, row.native_acceptance_revision, row.entry_plan_terms)
    market, symbol = row.market, row.asset
    if (plan is None or not isinstance(symbol, str) or not symbol.isascii() or not symbol.isalnum()
            or not 5 <= len(symbol) <= 20 or symbol != symbol.upper()
            or not LivePlanEvidenceRegistry.supported(market, plan.close_interval_ms)):
        return None
    return {'id': row.id, 'plan_scope': (market, symbol, plan.close_interval_ms)}
