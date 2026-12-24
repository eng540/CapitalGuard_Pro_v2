"""Token for the target terms already read by the scalar price evaluator."""
import logging
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from capitalguard.infrastructure.observability.swallow import log_swallowed as _log_swallowed

log = logging.getLogger(__name__)


def _term(value, *, field):
    try:
        number = Decimal(str(value))
        if not number.is_finite():
            raise InvalidOperation
        return number
    except (InvalidOperation, ValueError, TypeError) as exc:
        # Log the field/ordinal and input type, not raw data or exception text.
        _log_swallowed(log, 'scalar_target_terms:decimal', exc,
                       note=f'field={field}; input_type={type(value).__name__}')
    # Preserve unusable historical data in the token without making the whole
    # recommendation disappear from the price index or stop path.
    return ('INVALID', str(value))


def _target_levels(targets):
    # An unstated share (None, or the key absent) stays None in the monitoring
    # token: distinct from a written 0 at trigger build, hit recording and
    # edit-preservation alike, never silently rewritten as zero.
    # A raw non-dict slot ([null] legacy row) keeps its slot as an
    # invalid level instead of dropping the row from the index.
    return tuple((_term(target.get('price') if isinstance(target, dict) else None,
                         field=f'targets[{index}].price'),
                  None if not isinstance(target, dict)
                  or target.get('close_percent') is None
                  else _term(target.get('close_percent'),
                             field=f'targets[{index}].close_percent'))
                 for index, target in enumerate(targets or (), 1))


def _can_allocate(level):
    return level is not None and (not isinstance(level[1], Decimal) or level[1] > 0)


def target_edit_affected_slots(old_targets, new_targets):
    """Compute the scope of a TP_UPDATED event under the editor's row lock."""
    old, new = _target_levels(old_targets), _target_levels(new_targets)
    count = max(len(old), len(new))
    affected, first_allocation_change = set(), None
    for index in range(1, count + 1):
        before = old[index - 1] if index <= len(old) else None
        after = new[index - 1] if index <= len(new) else None
        if before != after:
            affected.add(index)
            if first_allocation_change is None and (_can_allocate(before) or _can_allocate(after)):
                first_allocation_change = index
    if first_allocation_change is not None:
        affected.update(range(first_allocation_change + 1, count + 1))
    if len(old) != len(new):
        affected.update(index for index in (len(old), len(new)) if index)
    return sorted(affected)


@dataclass(frozen=True)
class ScalarTargetTerms:
    edit_id: int | None
    level: tuple
    final: bool
    earlier_allocating: tuple


@dataclass(frozen=True)
class ScalarTargetSnapshot:
    levels: tuple
    edits: tuple

    def candidate(self, index):
        if not 1 <= index <= len(self.levels):
            return None
        offset = index - 1
        # Bind the actual prefix on candidate selection, not once per slot on
        # an index rebuild. This also detects an ORM row/select-in edit tear.
        earlier = tuple((prior, level) for prior, level in enumerate(self.levels[:offset], 1)
                        if _can_allocate(level))
        return ScalarTargetTerms(self.edits[offset], self.levels[offset], index == len(self.levels), earlier)


def scalar_target_terms(targets, events):
    levels = _target_levels(targets)
    slot_edits, legacy_edit = {}, 0
    for event in events:
        if event.event_type != 'TP_UPDATED' or event.id is None:
            continue
        affected = event.event_data.get('affected_target_slots_v1') if isinstance(event.event_data, dict) else None
        if not isinstance(affected, list) or any(type(index) is not int or index < 1 for index in affected):
            # Legacy events have no independently proved affected slots.
            legacy_edit = max(legacy_edit, event.id)
            continue
        for index in affected:
            slot_edits[index] = max(slot_edits.get(index, 0), event.id)

    return ScalarTargetSnapshot(levels, tuple(max(legacy_edit, slot_edits.get(index, 0)) or None
                                              for index in range(1, len(levels) + 1)))

HIT_TARGET_CHANGED = 'لا يمكن تعديل أو حذف هدف مصاب. أبقِ سعره وحصته المسجلين كما هما. لم يُحفظ أي تغيير.'
HIT_TARGET_UNPROVEN = 'لا يمكن تعديل الأهداف لأن سجل إصابة سابقة لا يثبت سعرها وحصتها. لم يُحفظ أي تغيير.'


def _hit_index(event_type):
    if isinstance(event_type, str) and event_type.startswith('TP') and event_type.endswith('_HIT'):
        ordinal = event_type[2:-4]
        if ordinal and ordinal[0] in '123456789' and ordinal.isascii() and ordinal.isdecimal():
            return int(ordinal)
    return None


def _exact_text_number(value, *, field):
    number = _term(value, field=field) if isinstance(value, str) else None
    return number if isinstance(number, Decimal) else None


def _native_effect_key(data):
    if not isinstance(data, dict):
        return None
    mode, revision = data.get('mode'), data.get('revision')
    seq, venue_ms = data.get('sequence'), data.get('venue_ts_ms')
    price = _exact_text_number(data.get('contract_price'), field='native.contract_price')
    if (mode not in ('NATIVE_BREAKOUT', 'NATIVE_LIMIT') or not isinstance(revision, str) or not revision
            or type(seq) is not int or seq < 0 or type(venue_ms) is not int or venue_ms <= 0
            or price is None or price <= 0):
        return None
    return mode, revision, seq, venue_ms, price


def _recorded_slot(hit, native_hits, native_partials):
    data = hit.event_data
    if not isinstance(data, dict):
        return None
    if 'scalar_target_commit' in data:
        # Keep the declared slot and the actual partial as separate facts.
        # Only the declared share is the requested list position's terms.
        # Both were recorded under the same row lock as the hit and exit.
        entry = data['scalar_target_commit']
        if not isinstance(entry, dict) or data.get('mode') != 'AUTO':
            return None
        price = _exact_text_number(entry.get('price'), field='scalar_target_commit.price')
        actual = _exact_text_number(entry.get('partial_close_percent'), field='scalar_target_commit.partial_close_percent')
        # declared_close_percent is explicitly null for an unstated share;
        # that proves the slot only with no partial close recorded for it.
        declared_raw = entry.get('declared_close_percent')
        declared = (None if declared_raw is None else
                    _exact_text_number(declared_raw, field='scalar_target_commit.declared_close_percent'))
        if (price is None or price <= 0 or actual is None
                or (declared is None and (declared_raw is not None or actual != 0))
                or (declared is not None and not 0 <= actual <= declared <= 100)
                or _term(data.get('price'), field='hit.price') != _term(float(price), field='hit.price_projection')):
            return None
        return price, declared

    # No inference from position, adjacent rows, rounded shares, or market
    # point alone. A native contract can name two targets at the same price
    # and point; use this typed identity only when it is unique in the ledger.
    key = _native_effect_key(data)
    if key is None or len(native_hits[key]) != 1 or len(native_partials[key]) != 1:
        return None
    partial = native_partials[key][0]
    share = _exact_text_number(partial.event_data.get('original_close_percent'), field='native.original_close_percent')
    if partial.id <= hit.id or share is None or not 0 < share <= 100:
        return None
    return key[-1], share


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
    replacement = _target_levels(new_targets)
    native_hits, native_partials = defaultdict(list), defaultdict(list)
    for row in recorded:
        if row.id in hit_ordinals or row.event_type == 'PARTIAL':
            key = _native_effect_key(row.event_data)
            if key is not None:
                (native_hits if row.id in hit_ordinals else native_partials)[key].append(row)
    for hit in recorded:
        idx = hit_ordinals.get(hit.id)
        if idx is None:
            continue
        if idx in seen:
            raise ValueError(HIT_TARGET_UNPROVEN)
        seen.add(idx)
        if idx > len(replacement):
            raise ValueError(HIT_TARGET_CHANGED)
        proven = _recorded_slot(hit, native_hits, native_partials)
        if proven is None:
            raise ValueError(HIT_TARGET_UNPROVEN)
        if replacement[idx - 1] != proven:
            raise ValueError(HIT_TARGET_CHANGED)
