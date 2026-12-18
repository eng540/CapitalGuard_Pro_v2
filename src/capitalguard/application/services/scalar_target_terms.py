"""Token for the target terms already read by the scalar price evaluator."""
from decimal import Decimal, InvalidOperation


def _term(value):
    try:
        number = Decimal(str(value))
        if number.is_finite():
            return number
    except (InvalidOperation, ValueError, TypeError):
        pass
    # Preserve unusable historical data in the token without making the whole
    # recommendation disappear from the price index or stop path.
    return ('INVALID', str(value))


def scalar_target_terms(targets, events):
    # Keep the edit watermark even for an ABA edit. The values also bind the
    # snapshot if an ORM row and its select-in events were read across a commit.
    version = max((event.id for event in events if event.id is not None and event.event_type == 'TP_UPDATED'), default=None)
    return version, tuple((_term(target.get('price')), _term(target.get('close_percent') or 0))
                          for target in (targets or ()))
