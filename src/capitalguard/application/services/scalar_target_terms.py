"""Token for the target terms already read by the scalar price evaluator."""
import logging
from decimal import Decimal, InvalidOperation

from capitalguard.infrastructure.observability.swallow import log_swallowed as _log_swallowed

log = logging.getLogger(__name__)


def _term(value, *, field='historical_target_evidence'):
    try:
        number = Decimal(str(value))
        if number.is_finite():
            return number
    except (InvalidOperation, ValueError, TypeError) as exc:
        # Log the field/ordinal and input type, not raw data or exception text.
        _log_swallowed(log, 'scalar_target_terms:decimal', exc,
                       note=f'field={field}; input_type={type(value).__name__}')
    # Preserve unusable historical data in the token without making the whole
    # recommendation disappear from the price index or stop path.
    return ('INVALID', str(value))


def scalar_target_terms(targets, events):
    # Keep the edit watermark even for an ABA edit. The values also bind the
    # snapshot if an ORM row and its select-in events were read across a commit.
    version = max((event.id for event in events if event.id is not None and event.event_type == 'TP_UPDATED'), default=None)
    return version, tuple((_term(target.get('price'), field=f'targets[{index}].price'),
                           _term(target.get('close_percent') or 0, field=f'targets[{index}].close_percent'))
                          for index, target in enumerate(targets or (), 1))


HIT_TARGET_CHANGED = 'لا يمكن تعديل أو حذف هدف مصاب. أبقِ سعره وحصته المسجلين كما هما. لم يُحفظ أي تغيير.'
HIT_TARGET_UNPROVEN = 'لا يمكن تعديل الأهداف لأن سجل إصابة سابقة لا يثبت سعرها وحصتها. لم يُحفظ أي تغيير.'


def _hit_index(event_type):
    if isinstance(event_type, str) and event_type.startswith('TP') and event_type.endswith('_HIT'):
        ordinal = event_type[2:-4]
        if ordinal and ordinal[0] in '123456789' and ordinal.isascii() and ordinal.isdecimal():
            return int(ordinal)
    return None


def _paired_partial(hit, after):
    """Use a matching adjacent writer effect, never the currently editable list."""
    if after is None or after.event_type != 'PARTIAL' or not isinstance(after.event_data, dict):
        return None
    partial = after.event_data
    mode = hit.get('mode')
    price_field = 'contract_price' if mode in ('NATIVE_BREAKOUT', 'NATIVE_LIMIT') else 'price'
    share_field = 'original_close_percent' if price_field == 'contract_price' else 'lifecycle_close_percent'
    if (mode not in ('AUTO', 'HISTORICAL_REPLAY', 'NATIVE_BREAKOUT', 'NATIVE_LIMIT')
            or any(hit.get(key) != partial.get(key) for key in
                   ('mode', 'venue_crossing', 'audit_key', 'revision', 'sequence', 'venue_ts_ms', 'venue_aggregate_id'))):
        return None
    price, share = _term(hit.get(price_field)), _term(partial.get(share_field))
    if isinstance(price, Decimal) and price > 0 and isinstance(share, Decimal) and 0 < share <= 100:
        if price == _term(partial.get(price_field)):
            return price, share
    return None


def _recorded_slot(hit, after):
    data = hit.event_data
    if not isinstance(data, dict):
        return None
    pair = _paired_partial(data, after)
    if 'scalar_target_commit' not in data:
        return pair  # no legacy assumption of 0% if the partial is missing
    entry = data['scalar_target_commit']
    if not isinstance(entry, dict) or data.get('mode') != 'AUTO':
        return None
    price, share = _term(entry.get('price')), _term(entry.get('partial_close_percent'))
    if not isinstance(price, Decimal) or price <= 0 or not isinstance(share, Decimal) or not 0 <= share <= 100:
        return None
    # Exact text is authoritative in new AUTO events. Cross-check their legacy
    # float projection and, when the share was positive, its companion event.
    projected_price = _term(float(price))
    if _term(data.get('price')) != projected_price:
        return None
    if share and pair != (projected_price, _term(float(share))):
        return None
    if not share and pair is not None:
        return None
    return price, share


def require_preserved_hit_targets(events, new_targets):
    """Under the recommendation row lock, reject before any amendment is staged."""
    events = tuple(events)
    hits = [(event, _hit_index(event.event_type)) for event in events]
    hits = [(event, ordinal) for event, ordinal in hits if ordinal is not None]
    if not hits:
        return
    if any(event.id is None for event, _ in hits):
        raise ValueError(HIT_TARGET_UNPROVEN)
    hit_ordinals = {event.id: ordinal for event, ordinal in hits}
    recorded = sorted((event for event in events if event.id is not None), key=lambda event: event.id)
    seen = set()
    _, replacement = scalar_target_terms(new_targets, ())
    for pos, hit in enumerate(recorded):
        idx = hit_ordinals.get(hit.id)
        if idx is None:
            continue
        if idx in seen:
            raise ValueError(HIT_TARGET_UNPROVEN)
        seen.add(idx)
        if idx > len(replacement):
            raise ValueError(HIT_TARGET_CHANGED)
        proven = _recorded_slot(hit, recorded[pos + 1] if pos + 1 < len(recorded) else None)
        if proven is None:
            raise ValueError(HIT_TARGET_UNPROVEN)
        if replacement[idx - 1] != proven:
            raise ValueError(HIT_TARGET_CHANGED)
