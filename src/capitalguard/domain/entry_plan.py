"""Terms and ordered effects of a recommendation with structured entry.

A plan is not a fill. This reducer accepts only already ordered effects from a
venue evidence owner. The existing recommendation lifecycle remains the writer.
"""
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Literal


HUNDRED = Decimal(100)


def _decimal(value) -> Decimal:
    if isinstance(value, bool):
        raise ValueError('Boolean is not a financial term.')
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ValueError('Invalid decimal financial term.') from exc
    if not amount.is_finite() or amount <= 0:
        raise ValueError('Financial terms must be finite and positive.')
    return amount


@dataclass(frozen=True)
class EntryLeg:
    price: Decimal
    # None = weight never stated (distinct from an explicit written 0).
    # A present-day plan may only be approved with every weight stated;
    # the unstated form is preserved so it is never silently read as 0/100.
    share: Decimal | None
    price_to: Decimal | None = None
    kind: Literal['LIMIT', 'CMP'] = 'LIMIT'

    @classmethod
    def from_terms(cls, terms: dict) -> 'EntryLeg':
        if not isinstance(terms, dict):
            raise ValueError("Each entry term must be an object.")
        kind = terms.get('kind', 'LIMIT')
        if kind not in {'LIMIT', 'CMP'}:
            raise ValueError('Unknown entry order kind.')
        price = _decimal(terms.get('price'))
        if 'weight' not in terms:
            share = HUNDRED
        elif terms.get('weight') is None:
            share = None
        else:
            raw = terms.get('weight')
            if isinstance(raw, bool):
                raise ValueError('Boolean is not a financial term.')
            try:
                share = Decimal(str(raw))
            except (InvalidOperation, ValueError, TypeError) as exc:
                raise ValueError('Invalid decimal financial term.') from exc
            # Written shares are stored at 0.01% precision; a finer written
            # share refuses instead of rounding. Explicit 0 stays explicit.
            if not share.is_finite() or share < 0 or share > HUNDRED or share != share.quantize(Decimal('0.01')):
                raise ValueError('Entry weights are written shares at 0.01% precision within 0..100%.')
        raw_end = terms.get('price_to')
        end = None if raw_end is None else _decimal(raw_end)
        if end is not None and (end == price or kind != 'LIMIT'):
            raise ValueError('A range needs two distinct prices and must be a limit leg.')
        return cls(price, share, end, kind)

    def permits_fill_price(self, price: Decimal) -> bool:
        # CMP has a written reference but only venue-owned acceptance supplies the execution price.
        return self.kind == 'CMP' or price == self.price or (self.price_to is not None and price == self.price_to)

    def as_terms(self) -> dict:
        return {'kind': self.kind, 'price': str(self.price),
                'weight': None if self.share is None else str(self.share),
                'price_to': None if self.price_to is None else str(self.price_to)}


@dataclass(frozen=True)
class EntryPlan:
    legs: tuple[EntryLeg, ...]
    close_interval_ms: int | None = None
    close_inclusive: bool = True

    @classmethod
    def from_terms(cls, entries: list[dict], close_interval_ms: int | None = None,
                   close_inclusive: bool = True) -> 'EntryPlan':
        if not isinstance(entries, list) or not 1 <= len(entries) <= 12:
            raise ValueError('A recommendation plan needs one to twelve entries.')
        legs = tuple(EntryLeg.from_terms(e) for e in entries)
        stated = [leg.share for leg in legs if leg.share is not None]
        # Partial weights are lawful: the unallocated remainder of planned
        # capital is declared, never normalized away. Over-allocation is not.
        if sum(stated, Decimal(0)) > HUNDRED:
            raise ValueError('Entry weights must total at most 100%.')
        if len(legs) == 1 and legs[0].price_to is not None and legs[0].share != HUNDRED:
            raise ValueError('A zone is one 100% order at the first touched edge.')
        if len(legs) == 1 and legs[0].price_to is None and stated and stated[0] == 0:
            raise ValueError('A single entry cannot carry an explicit zero weight.')
        if len({leg.price for leg in legs}) != len(legs):
            raise ValueError('Split entry levels must be distinct.')
        if len(legs) > 1 and (any(leg.price_to is not None for leg in legs)
                              or any(leg.kind == 'CMP' for leg in legs[1:])):
            raise ValueError('A range is one order; only the first split entry may be CMP.')
        if close_interval_ms is not None and (type(close_interval_ms) is not int or close_interval_ms < 60000
                or close_interval_ms % 60000 or 86400000 % close_interval_ms):
            raise ValueError('The close interval must be a whole number of minutes dividing a UTC day.')
        if type(close_inclusive) is not bool:
            raise ValueError("Invalid stop comparison mode.")
        return cls(legs, close_interval_ms, close_inclusive)

    def as_terms(self) -> dict:
        return {'legs': [leg.as_terms() for leg in self.legs], 'close_interval_ms': self.close_interval_ms, 'close_inclusive': self.close_inclusive}

    @property
    def weights_stated(self) -> bool:
        return all(leg.share is not None for leg in self.legs)

    @property
    def planned_share(self) -> Decimal | None:
        """Share of planned capital the written legs can ever fund."""
        if not self.weights_stated:
            return None
        return sum((leg.share for leg in self.legs), Decimal(0))

    @property
    def is_zone(self) -> bool:
        return len(self.legs) == 1 and self.legs[0].price_to is not None

    @property
    def is_weighted(self) -> bool:
        return len(self.legs) > 1


@dataclass(frozen=True)
class FinalCandle:
    symbol: str
    market: str
    open_ms: int
    end_ms: int  # exclusive UTC end time
    sealed_market_through_ms: int
    is_final: bool
    close: Decimal

    def matches(self, *, symbol: str, market: str, interval_ms: int, eligible_at_ms: int) -> bool:
        clocks = (self.open_ms, self.end_ms, self.sealed_market_through_ms)
        return (type(interval_ms) is int and interval_ms > 0 and type(eligible_at_ms) is int and eligible_at_ms > 0
                and self.symbol == symbol and self.market == market and self.is_final is True
                and all(type(clock) is int for clock in clocks)
                and self.open_ms >= 0 and self.end_ms > eligible_at_ms and self.open_ms % interval_ms == 0
                and self.end_ms - self.open_ms == interval_ms
                and self.sealed_market_through_ms > self.end_ms
                and isinstance(self.close, Decimal) and self.close.is_finite() and self.close > 0)


@dataclass(frozen=True)
class EntryPlanEffect:
    evidence_id: str
    position: int  # position in a venue-authorized effect order, NOT receipt/log ordering
    kind: Literal['FILL', 'TARGET', 'STOP']
    price: Decimal
    leg: int | None = None
    target: int | None = None
    close_share: Decimal | None = None  # target share of the whole actually filled quantity
    final_candle: FinalCandle | None = None
    # The evidence owner proves these legs were still unfilled immediately before a gap/close stop.
    # A candle by itself does not prove that condition.
    unfilled_at_stop: tuple[int, ...] = ()
    stop_exception: Literal['ORDERED_GAP', 'ORDERED_CANDLE_CLOSE'] | None = None

    def as_record(self) -> dict:
        candle = self.final_candle
        return {'id': self.evidence_id, 'position': self.position, 'kind': self.kind, 'price': str(self.price),
                'leg': self.leg, 'target': self.target, 'unfilled_at_stop': list(self.unfilled_at_stop),
                'stop_exception': self.stop_exception,
                'close_share': None if self.close_share is None else str(self.close_share),
                'final_candle': None if candle is None else {
                    'symbol': candle.symbol, 'market': candle.market, 'open_ms': candle.open_ms, 'end_ms': candle.end_ms,
                    'sealed_market_through_ms': candle.sealed_market_through_ms, 'is_final': candle.is_final,
                    'close': str(candle.close),
                }}

    @classmethod
    def from_record(cls, value: dict) -> 'EntryPlanEffect':
        close_share = value['close_share']
        candle_record = value['final_candle']
        if candle_record is not None:
            candle_record = FinalCandle(**dict(candle_record, close=_decimal(candle_record['close'])))
        return cls(value['id'], value['position'], value['kind'], _decimal(value['price']),
                   value['leg'], value['target'], None if close_share is None else _decimal(close_share), candle_record,
                   tuple(value['unfilled_at_stop']), value['stop_exception'])


@dataclass(frozen=True)
class EntryPlanState:
    events: tuple[EntryPlanEffect, ...] = ()
    fills: tuple[tuple[int, Decimal], ...] = ()
    cancelled: tuple[int, ...] = ()
    funded_share: Decimal = Decimal(0)
    closed_share: Decimal = Decimal(0)  # of funded quantity, not of the planned quantity
    entry_basis: Decimal | None = None
    exits: tuple[tuple[Decimal, Decimal], ...] = ()  # (price, share of funded quantity)

    @property
    def remaining_planned_share(self) -> Decimal:
        return self.funded_share * (HUNDRED - self.closed_share) / HUNDRED

    def planned_return_pct(self, plan: 'EntryPlan', side: str) -> Decimal | None:
        """The one governing result: per-leg capital-weighted return on
        planned capital, identical to the historical replay measurement.
        Each filled leg's allocated share earns its own price return; exit
        shares are of the funded quantity. Never an arithmetic-average
        entry scaled afterwards."""
        return plan_planned_return_pct(
            [(price, plan.legs[index].share) for index, price in self.fills],
            list(self.exits), side)


def plan_planned_return_pct(fills, exits, side: str) -> Decimal | None:
    """fills: [(price, share_pct of planned capital)]; exits: [(price,
    share_pct of funded quantity)]. Returns percent of planned capital."""
    if side not in ('LONG', 'SHORT') or not fills or not exits:
        return None
    sign = Decimal(1) if side == 'LONG' else Decimal(-1)
    try:
        total = Decimal(0)
        for exit_price, exit_share in exits:
            exit_price, exit_share = _decimal(exit_price), _decimal(exit_share)
            if exit_share <= 0 or exit_share > HUNDRED:
                return None
            for fill_price, fill_share in fills:
                fill_price = _decimal(fill_price)
                if fill_share is None:
                    return None
                fill_share = _decimal(fill_share)
                if fill_share <= 0 or fill_share > HUNDRED:
                    return None
                total += (exit_share / HUNDRED) * (fill_share / HUNDRED) \
                    * sign * (exit_price - fill_price) / fill_price * HUNDRED
        return total
    except (ArithmeticError, TypeError, ValueError):
        return None


def close_is_proved(*, plan: EntryPlan, candle: FinalCandle, symbol: str, market: str, side: str,
                    stop: Decimal, eligible_at_ms: int) -> bool:
    interval = plan.close_interval_ms
    if (interval is None or side not in ('LONG', 'SHORT') or not isinstance(candle, FinalCandle)
            or not candle.matches(symbol=symbol, market=market, interval_ms=interval, eligible_at_ms=eligible_at_ms)):
        return False
    try:
        stop = _decimal(stop)
    except ValueError:
        return False
    if candle.close == stop:
        return plan.close_inclusive
    return candle.close < stop if side == 'LONG' else candle.close > stop


def ordered_entry_plan(plan: EntryPlan, effects: tuple[EntryPlanEffect, ...], *,
                       symbol: str = "", market: str = "", side: str = "", stop: Decimal | None = None,
                       eligible_at_ms: int = 0) -> EntryPlanState | None:
    """Reduce a complete ledger prefix atomically, or reject it without speculative effects.

    Exact message retries are harmless. Ties with differing effects, changed
    repeats, and a new fill after any exit are not a valid ordered prefix.
    """
    by_id = {}
    seen_targets = set()
    filled: dict[int, Decimal] = {}
    actual = closed = Decimal(0)
    exits = []
    cancelled = ()
    seen_position = -1
    try:
        for event in effects:
            if not isinstance(event.evidence_id, str) or not event.evidence_id or type(event.position) is not int:
                return None
            prior = by_id.get(event.evidence_id)
            if prior is not None:
                if event != prior:
                    return None
                continue
            if event.position <= seen_position:
                return None
            seen_position = event.position
            price = _decimal(event.price)
            if (event.final_candle is not None or event.unfilled_at_stop or event.stop_exception) and event.kind != "STOP":
                return None
            if event.kind == 'FILL':
                index = event.leg
                if (type(index) is not int or not 0 <= index < len(plan.legs) or index in filled or exits
                        or event.target is not None or event.close_share is not None):
                    return None
                leg = plan.legs[index]
                if leg.share is None or not leg.permits_fill_price(price):
                    return None
                filled[index] = price
                actual += leg.share
            elif event.kind in {'TARGET', 'STOP'}:
                if not filled or closed >= HUNDRED or event.leg is not None:
                    return None
                pending = tuple(i for i in range(len(plan.legs)) if i not in filled) if not exits else ()
                if event.kind == 'TARGET':
                    if type(event.target) is not int or event.target < 1 or event.target in seen_targets:
                        return None
                    seen_targets.add(event.target)
                    amount = _decimal(event.close_share)
                    if amount > HUNDRED - closed:
                        return None
                else:
                    if event.target is not None or event.close_share is not None:
                        return None
                    allowed_exception = 'ORDERED_CANDLE_CLOSE' if plan.close_interval_ms is not None else 'ORDERED_GAP'
                    if pending:
                        # A continuous move to a deeper stop reaches the remaining entry first.
                        # Seeing the stop without that fill is insufficient unless a separate exception
                        # establishes the leg did not fill; never silently cancel a normal second leg.
                        if event.stop_exception != allowed_exception or event.unfilled_at_stop != pending:
                            return None
                    elif event.unfilled_at_stop or event.stop_exception:
                        return None
                    if plan.close_interval_ms is not None:
                        candle = event.final_candle
                        if not close_is_proved(plan=plan, candle=candle, symbol=symbol, market=market,
                                               side=side, stop=stop, eligible_at_ms=eligible_at_ms):
                            return None
                        if price != candle.close:
                            return None
                    elif event.final_candle is not None:
                        return None
                    amount = HUNDRED - closed
                if not exits:
                    cancelled = pending
                closed += amount
                exits.append((price, amount))
            else:
                return None
            by_id[event.evidence_id] = event
    except (ArithmeticError, AttributeError, ValueError, TypeError):
        return None
    basis = sum(plan.legs[index].share * price for index, price in filled.items()) / actual if filled and actual else None
    return EntryPlanState(tuple(by_id.values()), tuple(filled.items()), cancelled, actual, closed, basis, tuple(exits))


def reviewed_plan_terms(kind, revision, terms):
    """Read the eligible PLAN cohort without permitting a scalar fallback."""
    if (kind != 'PLAN' or not isinstance(revision, str) or not revision.startswith('telegram-plan:')
            or not isinstance(terms, dict)):
        return None
    try:
        plan = EntryPlan.from_terms(terms['legs'], terms['close_interval_ms'], terms['close_inclusive'])
        return plan if plan.as_terms() == terms else None
    except (ArithmeticError, KeyError, TypeError, ValueError):
        return None


def entry_plan_review_digest(draft):
    """Token binding for the financial values shown on the existing Telegram review."""
    import hashlib
    import json

    selected = {key: draft.get(key) for key in ('asset', 'market', 'side', 'order_type', 'entry',
                                                'stop_loss', 'targets', 'entry_plan_terms')}
    return hashlib.sha256(json.dumps(selected, sort_keys=True, separators=(',', ':'), default=str,
                                     allow_nan=False).encode()).hexdigest()
