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

Wiring into the live evaluation loop is deliberately not done here: the
alert service is owned by the phase-2 batch in flight, and this phase
must not overlap its files.  The index is complete and tested as the
component that loop will query.
"""
from bisect import bisect_left, bisect_right, insort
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


class CrossedLevelIndex:
    """Sorted levels per (market, symbol, state); query touches crossed only."""

    def __init__(self):
        self._buckets: dict[tuple[str, str, str], list[tuple[Decimal, int, IndexedLevel]]] = {}
        self._seq = 0
        self._last_event_id: dict[tuple[str, str], int] = {}
        self._held_events: dict[tuple[str, str], tuple[int, tuple[Crossing, ...]]] = {}

    # -- maintenance -----------------------------------------------------
    def _bucket(self, level: IndexedLevel):
        return self._buckets.setdefault((level.market, level.symbol, level.state), [])

    def add(self, level: IndexedLevel) -> None:
        self._seq += 1
        insort(self._bucket(level), (level.price, self._seq, level))

    def bulk_add(self, levels) -> None:
        by_bucket: dict[tuple[str, str, str], list] = {}
        for level in levels:
            self._seq += 1
            by_bucket.setdefault((level.market, level.symbol, level.state), []).append(
                (level.price, self._seq, level))
        for key, rows in by_bucket.items():
            bucket = self._buckets.setdefault(key, [])
            bucket.extend(rows)
            bucket.sort(key=lambda row: (row[0], row[1]))

    def remove_recommendation(self, recommendation_id: str) -> int:
        """Closed recommendations consume no live resources."""
        removed = 0
        for key, bucket in self._buckets.items():
            kept = [row for row in bucket if row[2].recommendation_id != recommendation_id]
            removed += len(bucket) - len(kept)
            self._buckets[key] = kept
        return removed

    def move_stop(self, recommendation_id: str, *, market: str, symbol: str,
                  new_price, kind: LevelKind = 'TRAILING_STOP') -> IndexedLevel:
        """Ratchet a trailing / break-even stop.  A stop only ever moves in
        the favourable direction; loosening is refused, and moving the
        stop is not itself a crossing."""
        if kind not in ('TRAILING_STOP', 'BREAK_EVEN'):
            raise ValueError('Only a trailing or break-even stop moves.')
        new_price = _decimal(new_price)
        for state in ('ACTIVE', 'PENDING', 'HELD'):
            bucket = self._buckets.get((market, symbol.upper(), state), [])
            for row in list(bucket):
                level = row[2]
                if level.recommendation_id == recommendation_id and level.kind in _STOP_KINDS:
                    if level.side == 'LONG' and new_price < level.price:
                        raise ValueError('A LONG stop never loosens downward.')
                    if level.side == 'SHORT' and new_price > level.price:
                        raise ValueError('A SHORT stop never loosens upward.')
                    bucket.remove(row)
                    moved = IndexedLevel(
                        level.recommendation_id, level.market, level.symbol, level.side,
                        kind, new_price, level.state, level.share, level.leg, level.target)
                    self.add(moved)
                    return moved
        raise KeyError(f'No stop level indexed for {recommendation_id}.')

    def __len__(self) -> int:
        return sum(len(bucket) for bucket in self._buckets.values())

    # -- crossing extraction ---------------------------------------------
    def crossed(self, *, market: str, symbol: str, previous_price, new_price,
                state: LevelState | None = None) -> tuple[Crossing, ...]:
        """Every level crossed between two evaluated prices, in crossing order.

        Up: previous < level <= new, ascending.  Down: new <= level <
        previous, descending.  A level equal to the previous price was
        crossed by the event that reached it, not again.
        """
        previous, new = _decimal(previous_price), _decimal(new_price)
        if previous == new:
            return ()
        if state is None:
            # One event can cross a pending entry leg and an active target;
            # both buckets merge in crossing order.  HELD never merges.
            merged = []
            for bucket_state in ('PENDING', 'ACTIVE'):
                merged.extend(self.crossed(market=market, symbol=symbol,
                                           previous_price=previous_price,
                                           new_price=new_price, state=bucket_state))
            merged.sort(key=lambda c: c.level.price,
                        reverse=_decimal(new_price) < _decimal(previous_price))
            return tuple(merged)
        bucket = self._buckets.get((market, symbol.upper(), state), [])
        prices = [row[0] for row in bucket]
        if new > previous:
            rows = bucket[bisect_right(prices, previous):bisect_right(prices, new)]
            return tuple(Crossing(row[2], row[2].price, 'UP') for row in rows)
        rows = bucket[bisect_left(prices, new):bisect_left(prices, previous)]
        return tuple(Crossing(row[2], row[2].price, 'DOWN') for row in reversed(rows))

    @staticmethod
    def _is_hit(crossing: Crossing) -> bool:
        """A level is hit only in its own direction: a LONG target on the
        way up, its stop and limit entry on the way down; SHORT mirrored.
        Crossing a target level backwards before entry is not a hit."""
        level = crossing.level
        favourable = 'UP' if level.side == 'LONG' else 'DOWN'
        if level.kind == 'TARGET':
            return crossing.direction == favourable
        return crossing.direction != favourable

    def _consume(self, crossings) -> None:
        """A crossed level never crosses twice.  Filling a zone leg also
        removes its far edge, so it can never fill a second time."""
        for crossing in crossings:
            level = crossing.level
            for bucket in self._buckets.values():
                bucket[:] = [row for row in bucket if not (
                    row[2] == level or (
                        level.kind == 'ENTRY' and row[2].kind == 'ENTRY'
                        and row[2].recommendation_id == level.recommendation_id
                        and row[2].leg == level.leg))]

    def apply_event(self, *, market: str, symbol: str, event_id: int,
                    previous_price, new_price, state: LevelState | None = None,
                    proven_continuous: bool = True) -> CrossedResult:
        """Apply one sequenced price event exactly once.

        A duplicate or out-of-order event id for the scope is a no-op, so
        re-reading the event log cannot produce a second financial effect.
        An unproven interval (gap / candle without finer trades) that
        crosses levels whose order decides a recommendation's result
        holds that recommendation's crossings pending aggTrades evidence;
        other recommendations in the same jump still proceed.
        """
        if type(event_id) is not int or event_id < 0:
            raise ValueError('An event id is a non-negative platform sequence.')
        scope = (market, symbol.upper())
        held_event = self._held_events.get(scope)
        if held_event is not None and held_event[0] == event_id:
            if not proven_continuous:
                return CrossedResult(duplicate=True,
                                     held=tuple(sorted({(c.level.recommendation_id,
                                                         'UNPROVEN_ORDER_STOP_VS_ENTRY_OR_TARGET')
                                                        for c in held_event[1]})))
            # Finer evidence proved the order: release exactly the held
            # crossings, consume them, and nothing else replays.
            del self._held_events[scope]
            self._consume(held_event[1])
            return CrossedResult(crossings=held_event[1])
        if event_id <= self._last_event_id.get(scope, -1):
            return CrossedResult(duplicate=True)
        self._last_event_id[scope] = event_id
        crossings = tuple(c for c in self.crossed(
            market=market, symbol=symbol, previous_price=previous_price,
            new_price=new_price, state=state) if self._is_hit(c))
        if proven_continuous or not crossings:
            self._consume(crossings)
            return CrossedResult(crossings=crossings)
        by_rec: dict[str, list[Crossing]] = {}
        for crossing in crossings:
            by_rec.setdefault(crossing.level.recommendation_id, []).append(crossing)
        kept, held_crossings, held = [], [], []
        for rec_id, group in by_rec.items():
            kinds = {c.level.kind for c in group}
            if _STOP_KINDS & kinds and kinds - _STOP_KINDS:
                held.append((rec_id, 'UNPROVEN_ORDER_STOP_VS_ENTRY_OR_TARGET'))
                held_crossings.extend(group)
            else:
                kept.extend(group)
        kept_ids = {id(c) for c in kept}
        kept = tuple(c for c in crossings if id(c) in kept_ids)
        self._consume(kept)
        if held_crossings:
            held_ids = {id(c) for c in held_crossings}
            self._held_events[scope] = (
                event_id, tuple(c for c in crossings if id(c) in held_ids))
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
