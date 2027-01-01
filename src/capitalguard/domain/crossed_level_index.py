"""Architecture phase 4: crossed-level index (blueprint section 3.4).

An active, price-ordered index of recommendation levels per market x symbol
x state.  A new price event touches only the levels crossed between the
previous evaluated price and the new price, extracted in price-crossing
order -- never insertion order -- so a jump over several levels cannot
skip one.  Closed recommendations are removed and consume no live
resources; pending and evidence-held levels live in separate buckets by
state and are never returned by a live query.

This module changes no lifecycle or result rule.  It extracts ordered
crossings and converts plan crossings into the existing
``EntryPlanEffect`` ledger entries, so the governing reducer
(``ordered_entry_plan``) remains the one writer of results.  The written
level is the execution price of a crossing (owner decision 2026-12-30:
the written stop governs), never the post-jump price.  When an interval
is not proven continuous and one jump crosses levels whose true order
decides the result (an entry leg and the stop, or a target and the
stop), the crossing is held pending finer aggTrades evidence instead of
inventing an order.

Live wiring (owner order 2026-12-31): the alert service queries this
same index for the triggers a live tick range actually touches
(``touched``) and evaluates only those plus triggers carrying a
non-price duty; the existing evaluation loop remains the one decision
writer, so no lifecycle or financial rule changes.  ``touched`` is a
pure query: it consumes nothing, so re-processing a tick returns the
same candidates and the lifecycle's own processed-event guards remain
the duplicate-effect barrier.
"""
from bisect import bisect_left, bisect_right
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Literal

from capitalguard.domain.entry_plan import EntryPlan, EntryPlanEffect, _decimal

LevelKind = Literal['ENTRY', 'TARGET', 'STOP', 'TRAILING_STOP', 'BREAK_EVEN']
LevelState = Literal['PENDING', 'ACTIVE', 'HELD']

_STOP_KINDS = frozenset({'STOP', 'TRAILING_STOP', 'BREAK_EVEN'})


@dataclass(frozen=True)
class IndexedLevel:
    recommendation_id: str
    market: str            # 'Spot' | 'Futures' -- a level is crossed only by its own market
    symbol: str
    side: Literal['LONG', 'SHORT']
    kind: LevelKind
    price: Decimal
    state: LevelState = 'ACTIVE'
    share: Decimal | None = None     # entry weight or target close share, as written
    leg: int | None = None           # entry-plan leg index for ENTRY
    target: int | None = None        # 1-based target number for TARGET
    order_type: str = 'LIMIT'        # ENTRY only: LIMIT | MARKET | STOP_MARKET
    reference_price: Decimal | None = None  # ENTRY approach reference, if known

    def __post_init__(self):
        if self.market not in ('Spot', 'Futures'):
            raise ValueError('A level belongs to Spot or Futures.')
        if self.side not in ('LONG', 'SHORT'):
            raise ValueError('A level belongs to LONG or SHORT.')
        if self.kind not in ('ENTRY', 'TARGET', 'STOP', 'TRAILING_STOP', 'BREAK_EVEN'):
            raise ValueError('Unknown level kind.')
        if self.state not in ('PENDING', 'ACTIVE', 'HELD'):
            raise ValueError('Unknown level state.')
        object.__setattr__(self, 'price', _decimal(self.price))
        object.__setattr__(self, 'symbol', self.symbol.upper())
        if self.share is not None:
            share = _decimal(self.share)
            if share > 100:
                raise ValueError('A written share cannot exceed 100%.')
            object.__setattr__(self, 'share', share)
        if self.kind == 'ENTRY' and type(self.leg) is not int:
            raise ValueError('An entry level names its plan leg.')
        if self.kind == 'TARGET' and (type(self.target) is not int or self.target < 1):
            raise ValueError('A target level names its 1-based target number.')
        order = str(getattr(self.order_type, 'value', self.order_type) or 'LIMIT').upper()
        if order not in ('LIMIT', 'MARKET', 'STOP_MARKET'):
            raise ValueError('Unknown order type.')
        object.__setattr__(self, 'order_type', order)
        if self.reference_price is not None:
            object.__setattr__(self, 'reference_price', _decimal(self.reference_price))

    @property
    def approach(self) -> str:
        """How a live range [low, high] touches this level, exactly as the
        governing activation contract decides it: 'UP_TO' hit iff
        price <= high, 'DOWN_TO' hit iff price >= low, 'CONTAIN' hit iff
        low <= price <= high, 'ALWAYS' hit on any tick.  Bucketing levels
        by approach makes a range query return only exact hits."""
        favourable = 'UP_TO' if self.side == 'LONG' else 'DOWN_TO'
        adverse = 'DOWN_TO' if self.side == 'LONG' else 'UP_TO'
        if self.kind == 'TARGET':
            return favourable
        if self.kind in _STOP_KINDS:
            return adverse
        # ENTRY
        if self.order_type == 'MARKET':
            return 'ALWAYS'
        if self.order_type == 'STOP_MARKET':
            return favourable
        ref = self.reference_price
        if ref is None:
            return 'CONTAIN'
        if self.side == 'LONG':
            return 'DOWN_TO' if self.price < ref else 'UP_TO'
        return 'UP_TO' if self.price > ref else 'DOWN_TO'


@dataclass(frozen=True)
class Crossing:
    level: IndexedLevel
    execution_price: Decimal   # the written level, never the post-jump price
    direction: Literal['UP', 'DOWN']


@dataclass(frozen=True)
class CrossedResult:
    crossings: tuple[Crossing, ...] = ()
    # recommendation_id -> reason its crossings are held for finer evidence
    held: tuple[tuple[str, str], ...] = ()
    duplicate: bool = False


@dataclass
class _Bucket:
    """Parallel sorted keys and levels: keys[i] orders levels[i].

    Range queries binary-search ``keys`` directly (O(log n + k)); no
    price list is ever rebuilt per query.
    """
    keys: list = field(default_factory=list)    # list[tuple[Decimal, int]]
    levels: list = field(default_factory=list)  # list[IndexedLevel]


@dataclass
class _DeferredEvent:
    crossings: tuple
    proven_continuous: bool


class CrossedLevelIndex:
    """Sorted levels per (market, symbol, state); query touches crossed only.

    Held-event fencing: when an unproven event holds a recommendation's
    crossings, that recommendation is frozen in its scope.  Later events
    never affect it -- their crossings for it are deferred behind the
    held event and release only after it, in event order.  Held events
    are stored per event id, so a second held event can never overwrite
    the first, and replaying a held event after later events releases
    exactly its own crossings followed by the deferred queue in order.
    Removing a recommendation purges its held and deferred crossings.
    """

    def __init__(self):
        self._buckets: dict[tuple[str, str, str], _Bucket] = {}
        # Range-touch buckets keyed (market, symbol, state, approach):
        # the same levels, sorted, so a live [low, high] query binary
        # searches each approach bucket and returns only exact hits.
        self._touch_buckets: dict[tuple[str, str, str, str], _Bucket] = {}
        self._touch_at: dict[int, tuple[tuple[str, str, str, str], tuple]] = {}
        self._seq = 0
        self._last_event_id: dict[tuple[str, str], int] = {}
        # scope -> event_id -> held crossings (never overwritten)
        self._held_events: dict[tuple[str, str], dict[int, tuple[Crossing, ...]]] = {}
        # scope -> event_id -> crossings deferred behind a held event
        self._deferred: dict[tuple[str, str], dict[int, _DeferredEvent]] = {}
        # scope -> recommendation_id -> held event ids freezing it
        self._frozen: dict[tuple[str, str], dict[str, set[int]]] = {}
        # level ids claimed by a held or deferred crossing: never re-cross
        self._reserved: set[int] = set()
        # id(level) -> (bucket key, sort key); recommendation -> level ids
        self._level_at: dict[int, tuple[tuple[str, str, str], tuple]] = {}
        self._by_rec: dict[str, set[int]] = {}
        self._by_leg: dict[tuple[str, int], set[int]] = {}

    # -- maintenance -----------------------------------------------------
    def _bucket(self, level: IndexedLevel) -> _Bucket:
        return self._buckets.setdefault((level.market, level.symbol, level.state), _Bucket())

    def _register(self, level: IndexedLevel, bucket_key, sort_key) -> None:
        self._level_at[id(level)] = (bucket_key, sort_key)
        self._touch_at[id(level)] = (
            (level.market, level.symbol, level.state, level.approach), sort_key)
        self._by_rec.setdefault(level.recommendation_id, set()).add(id(level))
        if level.kind == 'ENTRY':
            self._by_leg.setdefault((level.recommendation_id, level.leg), set()).add(id(level))

    def add(self, level: IndexedLevel) -> None:
        self._seq += 1
        sort_key = (level.price, self._seq)
        bucket = self._bucket(level)
        at = bisect_left(bucket.keys, sort_key)
        bucket.keys.insert(at, sort_key)
        bucket.levels.insert(at, level)
        touch = self._touch_buckets.setdefault(
            (level.market, level.symbol, level.state, level.approach), _Bucket())
        at = bisect_left(touch.keys, sort_key)
        touch.keys.insert(at, sort_key)
        touch.levels.insert(at, level)
        self._register(level, (level.market, level.symbol, level.state), sort_key)

    def bulk_add(self, levels) -> None:
        by_bucket: dict[tuple[str, str, str], list] = {}
        for level in levels:
            self._seq += 1
            sort_key = (level.price, self._seq)
            bucket_key = (level.market, level.symbol, level.state)
            by_bucket.setdefault(bucket_key, []).append((sort_key, level))
            self._register(level, bucket_key, sort_key)
        for bucket_key, rows in by_bucket.items():
            bucket = self._buckets.setdefault(bucket_key, _Bucket())
            rows.extend(zip(bucket.keys, bucket.levels))
            rows.sort(key=lambda row: row[0])
            bucket.keys = [row[0] for row in rows]
            bucket.levels = [row[1] for row in rows]
        by_touch: dict[tuple[str, str, str, str], list] = {}
        for rows in by_bucket.values():
            for sort_key, level in rows:
                by_touch.setdefault(
                    (level.market, level.symbol, level.state, level.approach),
                    []).append((sort_key, level))
        for touch_key, rows in by_touch.items():
            bucket = self._touch_buckets.setdefault(touch_key, _Bucket())
            # Rows already in the touch bucket are exactly the levels
            # _register recorded before this bulk_add; merge by sort key
            # identity so a level is never duplicated.
            seen = {id(level) for level in bucket.levels}
            merged = list(zip(bucket.keys, bucket.levels)) + [
                row for row in rows if id(row[1]) not in seen]
            merged.sort(key=lambda row: row[0])
            bucket.keys = [row[0] for row in merged]
            bucket.levels = [row[1] for row in merged]

    def _remove_level_id(self, level_id: int) -> bool:
        at = self._level_at.pop(level_id, None)
        if at is None:
            return False
        touch_at = self._touch_at.pop(level_id, None)
        if touch_at is not None:
            touch_key, touch_sort = touch_at
            touch = self._touch_buckets.get(touch_key)
            if touch is not None:
                index = bisect_left(touch.keys, touch_sort)
                if index < len(touch.keys) and touch.keys[index] == touch_sort:
                    del touch.keys[index]
                    del touch.levels[index]
        bucket_key, sort_key = at
        bucket = self._buckets.get(bucket_key)
        if bucket is not None:
            index = bisect_left(bucket.keys, sort_key)
            if index < len(bucket.keys) and bucket.keys[index] == sort_key:
                level = bucket.levels[index]
                del bucket.keys[index]
                del bucket.levels[index]
                self._by_rec.get(level.recommendation_id, set()).discard(level_id)
                if level.kind == 'ENTRY':
                    self._by_leg.get((level.recommendation_id, level.leg), set()).discard(level_id)
        self._reserved.discard(level_id)
        return True

    def remove_recommendation(self, recommendation_id: str) -> int:
        """Closed recommendations consume no live resources.

        Held and deferred crossings of the recommendation are purged
        with its levels, so a later replay can never release them.
        """
        removed = 0
        for level_id in list(self._by_rec.get(recommendation_id, ())):
            if self._remove_level_id(level_id):
                removed += 1
        self._by_rec.pop(recommendation_id, None)
        for scope in list(self._held_events):
            events = self._held_events[scope]
            for event_id in list(events):
                kept = tuple(c for c in events[event_id]
                             if c.level.recommendation_id != recommendation_id)
                if kept:
                    events[event_id] = kept
                else:
                    del events[event_id]
            if not events:
                del self._held_events[scope]
        for scope in list(self._deferred):
            events = self._deferred[scope]
            for event_id in list(events):
                entry = events[event_id]
                kept = tuple(c for c in entry.crossings
                             if c.level.recommendation_id != recommendation_id)
                if kept:
                    events[event_id] = _DeferredEvent(kept, entry.proven_continuous)
                else:
                    del events[event_id]
            if not events:
                del self._deferred[scope]
        for scope in list(self._frozen):
            self._frozen[scope].pop(recommendation_id, None)
            if not self._frozen[scope]:
                del self._frozen[scope]
        return removed

    def move_stop(self, recommendation_id: str, *, market: str, symbol: str,
                  new_price, kind: LevelKind = 'TRAILING_STOP') -> IndexedLevel:
        """Ratchet a trailing / break-even stop.  A stop only ever moves in
        the favourable direction; loosening is refused, and moving the
        stop is not itself a crossing.  A frozen recommendation's stop
        cannot move over its held crossings."""
        if kind not in ('TRAILING_STOP', 'BREAK_EVEN'):
            raise ValueError('Only a trailing or break-even stop moves.')
        scope = (market, symbol.upper())
        if recommendation_id in self._frozen.get(scope, {}):
            raise ValueError('A held recommendation is frozen until its held event resolves.')
        new_price = _decimal(new_price)
        for level_id in list(self._by_rec.get(recommendation_id, ())):
            bucket_key, sort_key = self._level_at[level_id]
            if bucket_key[:2] != scope:
                continue
            bucket = self._buckets[bucket_key]
            level = bucket.levels[bisect_left(bucket.keys, sort_key)]
            if level.kind not in _STOP_KINDS:
                continue
            if level.side == 'LONG' and new_price < level.price:
                raise ValueError('A LONG stop never loosens downward.')
            if level.side == 'SHORT' and new_price > level.price:
                raise ValueError('A SHORT stop never loosens upward.')
            self._remove_level_id(level_id)
            moved = IndexedLevel(
                level.recommendation_id, level.market, level.symbol, level.side,
                kind, new_price, level.state, level.share, level.leg, level.target,
                level.order_type, level.reference_price)
            self.add(moved)
            return moved
        raise KeyError(f'No stop level indexed for {recommendation_id}.')

    def __len__(self) -> int:
        return sum(len(bucket.levels) for bucket in self._buckets.values())

    # -- crossing extraction ---------------------------------------------
    def crossed(self, *, market: str, symbol: str, previous_price, new_price,
                state: LevelState | None = None) -> tuple[Crossing, ...]:
        """Every level crossed between two evaluated prices, in crossing order.

        Up: previous < level <= new, ascending.  Down: new <= level <
        previous, descending.  A level equal to the previous price was
        crossed by the event that reached it, not again.  The range is
        located by binary search over the bucket's parallel keys, so a
        query costs O(log n + k) for k crossed levels.  Levels claimed
        by a held or deferred crossing never cross again.
        """
        previous, new = _decimal(previous_price), _decimal(new_price)
        if previous == new:
            return ()
        if state is None:
            # One event can cross a pending entry leg and an active target;
            # both buckets merge in crossing order.  HELD never merges.
            pending = self.crossed(market=market, symbol=symbol,
                                   previous_price=previous_price,
                                   new_price=new_price, state='PENDING')
            active = self.crossed(market=market, symbol=symbol,
                                  previous_price=previous_price,
                                  new_price=new_price, state='ACTIVE')
            merged, i, j = [], 0, 0
            up = new > previous
            while i < len(pending) and j < len(active):
                take_pending = (pending[i].level.price <= active[j].level.price) if up \
                    else (pending[i].level.price >= active[j].level.price)
                if take_pending:
                    merged.append(pending[i]); i += 1
                else:
                    merged.append(active[j]); j += 1
            merged.extend(pending[i:])
            merged.extend(active[j:])
            return tuple(merged)
        bucket = self._buckets.get((market, symbol.upper(), state))
        if bucket is None or not bucket.keys:
            return ()
        if new > previous:
            lo = bisect_right(bucket.keys, (previous, float('inf')))
            hi = bisect_right(bucket.keys, (new, float('inf')))
            levels = bucket.levels[lo:hi]
            return tuple(Crossing(level, level.price, 'UP') for level in levels
                         if id(level) not in self._reserved)
        lo = bisect_left(bucket.keys, (new, -1))
        hi = bisect_left(bucket.keys, (previous, -1))
        levels = bucket.levels[lo:hi]
        return tuple(Crossing(level, level.price, 'DOWN') for level in reversed(levels)
                     if id(level) not in self._reserved)

    def touched(self, *, market: str, symbol: str, low_price, high_price,
                state: LevelState | None = None) -> tuple[Crossing, ...]:
        """Exact live range-touch hits for one tick [low, high].

        This is the live-loop query: a level is returned iff the
        governing touch predicate for its kind/side/order/reference is
        met by this range (see ``IndexedLevel.approach``), located by
        binary search in each approach bucket -- O(log n + k) for k
        hits, never a scan of untouched levels.  Pure query: nothing
        is consumed, reserved, or reordered, so re-processing the same
        tick returns the same hits; duplicate financial effect remains
        barred by the lifecycle's processed-event guards, exactly as
        before this wiring.  HELD levels never return live; levels
        claimed by a held/deferred crossing never return either.
        """
        low, high = _decimal(low_price), _decimal(high_price)
        if low > high:
            low, high = high, low
        states = (state,) if state is not None else ('PENDING', 'ACTIVE')
        hits: list[Crossing] = []
        for st in states:
            if st == 'HELD':
                continue
            for approach in ('UP_TO', 'DOWN_TO', 'CONTAIN', 'ALWAYS'):
                bucket = self._touch_buckets.get(
                    (market, symbol.upper(), st, approach))
                if bucket is None or not bucket.keys:
                    continue
                if approach == 'UP_TO':
                    lo, hi = 0, bisect_right(bucket.keys, (high, float('inf')))
                    direction = 'UP'
                elif approach == 'DOWN_TO':
                    lo, hi = bisect_left(bucket.keys, (low, -1)), len(bucket.keys)
                    direction = 'DOWN'
                elif approach == 'CONTAIN':
                    lo = bisect_left(bucket.keys, (low, -1))
                    hi = bisect_right(bucket.keys, (high, float('inf')))
                    direction = 'DOWN'
                else:
                    lo, hi, direction = 0, len(bucket.keys), 'UP'
                for level in bucket.levels[lo:hi]:
                    if id(level) not in self._reserved:
                        hits.append(Crossing(level, level.price, direction))
        hits.sort(key=lambda c: (c.level.price, c.level.recommendation_id,
                                 c.level.kind, c.level.target or 0,
                                 c.level.leg if c.level.leg is not None else -1))
        return tuple(hits)

    @staticmethod
    def _is_hit(crossing: Crossing) -> bool:
        """A level is hit only in its own direction: a LONG target on the
        way up, its stop and limit entry on the way down; SHORT mirrored.
        Crossing a target level backwards before entry is not a hit."""
        level = crossing.level
        favourable = 'UP' if level.side == 'LONG' else 'DOWN'
        if level.kind == 'TARGET':
            return crossing.direction == favourable
        if level.kind == 'ENTRY' and level.order_type in ('STOP_MARKET', 'MARKET'):
            return crossing.direction == favourable
        return crossing.direction != favourable

    def _consume(self, crossings) -> None:
        """A crossed level never crosses twice.  Filling a zone leg also
        removes its far edge, so it can never fill a second time."""
        for crossing in crossings:
            level = crossing.level
            if level.kind == 'ENTRY':
                for sibling_id in list(self._by_leg.get(
                        (level.recommendation_id, level.leg), ())):
                    self._remove_level_id(sibling_id)
            self._remove_level_id(id(level))

    @staticmethod
    def _ambiguous(group) -> bool:
        kinds = {c.level.kind for c in group}
        return bool(_STOP_KINDS & kinds and kinds - _STOP_KINDS)

    def _freeze(self, scope, rec_id: str, event_id: int) -> None:
        self._frozen.setdefault(scope, {}).setdefault(rec_id, set()).add(event_id)

    def _hold(self, scope, event_id: int, group) -> None:
        """Store held crossings under their own event id; an existing
        held event is merged into, never overwritten."""
        events = self._held_events.setdefault(scope, {})
        events[event_id] = events.get(event_id, ()) + tuple(group)
        for crossing in group:
            self._reserved.add(id(crossing.level))
            self._freeze(scope, crossing.level.recommendation_id, event_id)

    def _live_crossings(self, crossings):
        """Drop stale crossings whose level is no longer indexed.

        A deferred (or held) crossing can outlive its level: consuming
        one edge of a zone leg removes the far-edge sibling, so a far
        edge deferred behind a held event is stale by the time it would
        release and must never fill the leg a second time.
        """
        return tuple(c for c in crossings if id(c.level) in self._level_at)

    def _drain_deferred(self, scope):
        """Release deferred crossings whose recommendation is no longer
        frozen, in event order.  A deferred unproven group whose order
        is ambiguous becomes a held event of its own and re-freezes its
        recommendation for everything behind it.  Stale deferred
        crossings (level already consumed, e.g. a zone far edge whose
        near-edge sibling filled) are filtered and never released;
        each released crossing is consumed immediately so a sibling in
        a later deferred event is stale before its turn."""
        released: list[Crossing] = []
        held: list[tuple[str, str]] = []
        events = self._deferred.get(scope, {})
        for event_id in sorted(list(events)):
            entry = events[event_id]
            live = self._live_crossings(entry.crossings)
            if not live:
                del events[event_id]
                continue
            entry = _DeferredEvent(live, entry.proven_continuous)
            by_rec: dict[str, list[Crossing]] = {}
            for crossing in entry.crossings:
                by_rec.setdefault(crossing.level.recommendation_id, []).append(crossing)
            decisions: dict[str, str] = {}
            for rec_id, group in by_rec.items():
                if rec_id in self._frozen.get(scope, {}):
                    decisions[rec_id] = 'wait'
                elif not entry.proven_continuous and self._ambiguous(group):
                    decisions[rec_id] = 'hold'
                else:
                    decisions[rec_id] = 'release'
            remaining = []
            for crossing in entry.crossings:
                decision = decisions[crossing.level.recommendation_id]
                if decision == 'release':
                    # A sibling consumed earlier in this drain (zone near
                    # edge) makes this crossing stale before its turn.
                    if id(crossing.level) not in self._level_at:
                        continue
                    released.append(crossing)
                    self._consume((crossing,))
                elif decision == 'wait':
                    remaining.append(crossing)
            for rec_id, group in by_rec.items():
                if decisions[rec_id] == 'hold':
                    live_group = self._live_crossings(group)
                    if live_group:
                        self._hold(scope, event_id, live_group)
                        held.append((rec_id, 'UNPROVEN_ORDER_STOP_VS_ENTRY_OR_TARGET'))
            if remaining:
                events[event_id] = _DeferredEvent(tuple(remaining), entry.proven_continuous)
            else:
                del events[event_id]
        if events == {} and scope in self._deferred:
            del self._deferred[scope]
        return released, held

    def apply_event(self, *, market: str, symbol: str, event_id: int,
                    previous_price, new_price, state: LevelState | None = None,
                    proven_continuous: bool = True) -> CrossedResult:
        """Apply one sequenced price event exactly once.

        A duplicate or out-of-order event id for the scope is a no-op, so
        re-reading the event log cannot produce a second financial effect.
        An unproven interval (gap / candle without finer trades) that
        crosses levels whose order decides a recommendation's result
        holds that recommendation's crossings pending aggTrades evidence
        and freezes it: later events defer behind the held event instead
        of affecting it, other recommendations still proceed, and no
        held event is ever overwritten by a later one.
        """
        if type(event_id) is not int or event_id < 0:
            raise ValueError('An event id is a non-negative platform sequence.')
        scope = (market, symbol.upper())
        held_crossings = self._held_events.get(scope, {}).get(event_id)
        if held_crossings is not None:
            if not proven_continuous:
                return CrossedResult(duplicate=True, held=tuple(sorted(
                    {(c.level.recommendation_id,
                      'UNPROVEN_ORDER_STOP_VS_ENTRY_OR_TARGET')
                     for c in held_crossings})))
            # Finer evidence proved the order: release exactly the held
            # crossings, then the deferred queue behind them in order.
            del self._held_events[scope][event_id]
            if not self._held_events[scope]:
                del self._held_events[scope]
            for rec_id in {c.level.recommendation_id for c in held_crossings}:
                freezing = self._frozen.get(scope, {}).get(rec_id, set())
                freezing.discard(event_id)
                if not freezing and scope in self._frozen:
                    self._frozen[scope].pop(rec_id, None)
            # Filter stale held crossings sequentially: consuming a zone
            # near edge removes its far-edge sibling, so a far edge held
            # in the same (or a later) event never fills the leg again.
            live_held: list[Crossing] = []
            for crossing in held_crossings:
                if id(crossing.level) not in self._level_at:
                    continue
                live_held.append(crossing)
                self._consume((crossing,))
            released, held = self._drain_deferred(scope)
            return CrossedResult(crossings=tuple(live_held) + tuple(released),
                                 held=tuple(sorted(held)))
        deferred = self._deferred.get(scope, {}).get(event_id)
        if deferred is not None:
            if proven_continuous and not deferred.proven_continuous:
                self._deferred[scope][event_id] = _DeferredEvent(
                    deferred.crossings, True)
            return CrossedResult(duplicate=True, held=tuple(sorted(
                {(c.level.recommendation_id, 'HELD_PENDING_EARLIER_EVENT')
                 for c in deferred.crossings})))
        if event_id <= self._last_event_id.get(scope, -1):
            return CrossedResult(duplicate=True)
        self._last_event_id[scope] = event_id
        crossings = tuple(c for c in self.crossed(
            market=market, symbol=symbol, previous_price=previous_price,
            new_price=new_price, state=state) if self._is_hit(c))
        if not crossings:
            return CrossedResult()
        by_rec: dict[str, list[Crossing]] = {}
        for crossing in crossings:
            by_rec.setdefault(crossing.level.recommendation_id, []).append(crossing)
        frozen = self._frozen.get(scope, {})
        kept, held, deferred_crossings = [], [], []
        for rec_id, group in by_rec.items():
            if rec_id in frozen:
                deferred_crossings.extend(group)
                held.append((rec_id, 'HELD_PENDING_EARLIER_EVENT'))
            elif not proven_continuous and self._ambiguous(group):
                self._hold(scope, event_id, group)
                held.append((rec_id, 'UNPROVEN_ORDER_STOP_VS_ENTRY_OR_TARGET'))
            else:
                kept.extend(group)
        if deferred_crossings:
            for crossing in deferred_crossings:
                self._reserved.add(id(crossing.level))
            deferred_ids = {id(c) for c in deferred_crossings}
            self._deferred.setdefault(scope, {})[event_id] = _DeferredEvent(
                tuple(c for c in crossings if id(c) in deferred_ids),
                proven_continuous)
        kept_ids = {id(c) for c in kept}
        kept = tuple(c for c in crossings if id(c) in kept_ids)
        self._consume(kept)
        return CrossedResult(crossings=kept, held=tuple(sorted(held)))


def levels_for_plan(*, recommendation_id: str, market: str, symbol: str, side: str,
                    plan: EntryPlan, targets, stop_price,
                    filled_legs=frozenset(), hit_targets=frozenset(),
                    trailing_stop_price=None, break_even_price=None,
                    state: LevelState = 'ACTIVE') -> tuple[IndexedLevel, ...]:
    """Index rows for one structured plan, exactly as written.

    A zone indexes both edges of its single 100% leg: the first touched
    edge fills it, and removing the leg after that fill means the far
    edge can never fill a second time or move an average.  Weighted legs
    index separately with their written shares, never normalized.
    Already filled legs and hit targets are not indexed.  A trailing or
    break-even stop replaces the fixed stop row.
    """
    rows: list[IndexedLevel] = []
    for index, leg in enumerate(plan.legs):
        if index in filled_legs:
            continue
        rows.append(IndexedLevel(recommendation_id, market, symbol, side, 'ENTRY',
                                 leg.price, 'PENDING' if state == 'ACTIVE' else state,
                                 leg.share, leg=index))
        if leg.price_to is not None:
            rows.append(IndexedLevel(recommendation_id, market, symbol, side, 'ENTRY',
                                     leg.price_to, 'PENDING' if state == 'ACTIVE' else state,
                                     leg.share, leg=index))
    for number, (price, share) in enumerate(targets, start=1):
        if number in hit_targets:
            continue
        rows.append(IndexedLevel(recommendation_id, market, symbol, side, 'TARGET',
                                 price, state, share, target=number))
    if break_even_price is not None:
        rows.append(IndexedLevel(recommendation_id, market, symbol, side, 'BREAK_EVEN',
                                 break_even_price, state))
    elif trailing_stop_price is not None:
        rows.append(IndexedLevel(recommendation_id, market, symbol, side, 'TRAILING_STOP',
                                 trailing_stop_price, state))
    elif stop_price is not None:
        rows.append(IndexedLevel(recommendation_id, market, symbol, side, 'STOP',
                                 stop_price, state))
    return tuple(rows)


def to_plan_effects(crossings, *, evidence_prefix: str,
                    start_position: int = 0) -> tuple[EntryPlanEffect, ...]:
    """Ordered ledger effects for one recommendation's crossings.

    Positions follow crossing order, execution prices are the written
    levels, and a zone's second edge in the same jump is dropped because
    the leg already filled at the first touched edge.
    """
    effects: list[EntryPlanEffect] = []
    filled_legs: set[int] = set()
    for crossing in crossings:
        level = crossing.level
        if level.kind == 'ENTRY':
            if level.leg in filled_legs:
                continue
            filled_legs.add(level.leg)
            effects.append(EntryPlanEffect(
                f'{evidence_prefix}:fill:{level.leg}', start_position + len(effects),
                'FILL', crossing.execution_price, leg=level.leg))
        elif level.kind == 'TARGET':
            effects.append(EntryPlanEffect(
                f'{evidence_prefix}:target:{level.target}', start_position + len(effects),
                'TARGET', crossing.execution_price, target=level.target,
                close_share=level.share))
        else:
            effects.append(EntryPlanEffect(
                f'{evidence_prefix}:stop', start_position + len(effects),
                'STOP', crossing.execution_price))
    return tuple(effects)
