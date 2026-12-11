"""Proposed Stage C contract for tests only; no legacy or runtime imports."""
from dataclasses import dataclass
from decimal import Decimal


class InvalidEvidence(ValueError):
    pass


@dataclass(frozen=True)
class Position:
    namespace: str
    reference: str
    side: str
    entry: Decimal


@dataclass(frozen=True)
class Exit:
    namespace: str
    reference: str
    effect_key: str
    order: int
    selected_price: Decimal
    original_share: Decimal
    terminal: bool = False


@dataclass(frozen=True)
class Result:
    closed_share: Decimal
    weighted: Decimal
    last: Decimal | None
    accepted_keys: tuple[str, ...]


def positive(value):
    return isinstance(value, Decimal) and value.is_finite() and value > 0


def calculate(position: Position, exits: tuple[Exit, ...]) -> Result:
    if position.side not in ('LONG', 'SHORT') or not positive(position.entry):
        raise InvalidEvidence('invalid basis')
    accepted = {}
    for exit in exits:
        if (exit.namespace, exit.reference) != (position.namespace, position.reference):
            raise InvalidEvidence('mixed identity')
        if not exit.effect_key or type(exit.order) is not int or exit.order <= 0:
            raise InvalidEvidence('invalid event identity')
        previous = accepted.setdefault(exit.effect_key, exit)
        if previous != exit:
            raise InvalidEvidence('conflicting effect')
    if len({e.order for e in accepted.values()}) != len(accepted):
        raise InvalidEvidence('ambiguous order')
    closed = weighted = Decimal(0)
    last = None
    ended = False
    order = sorted(accepted.values(), key=lambda e: e.order)
    for e in order:
        if ended or not positive(e.selected_price) or not positive(e.original_share):
            raise InvalidEvidence('invalid or late exit')
        closed += e.original_share
        if closed > 100 or (e.terminal and closed != 100) or (closed == 100 and not e.terminal):
            raise InvalidEvidence('invalid closure share')
        sign = Decimal(1) if position.side == 'LONG' else Decimal(-1)
        last = sign * (e.selected_price - position.entry) / position.entry * 100
        weighted += last * e.original_share / 100
        ended = e.terminal
    return Result(closed, weighted, last, tuple(e.effect_key for e in order))
