"""Read-only verdict on the exact committed paper activation, not current market health."""
from decimal import Decimal
import re

from capitalguard.domain.native_spot_paper import is_native_spot_paper_revision


PROVED = 'PROVED'
NOT_PROVED = 'NOT_PROVED'
UNAVAILABLE = 'UNAVAILABLE'


def _dict(value):
    return value if isinstance(value, dict) else {}


def _int(value):
    return type(value) is int and value >= 0


def _activation_progress(progress, events):
    """Select only the receipt retained at activation after a proven exit advanced the working marker."""
    marker = _dict(progress.get('acceptance_order'))
    effect = _dict(marker.get('effect'))
    kind = effect.get('event')
    expected = 'PARTIAL' if kind == 'PARTIAL' else 'FINAL_CLOSE' if kind == 'EXIT_BATCH' else None
    receipt = _dict(progress.get('spot_activation_receipt'))
    if expected is None or not receipt:
        return progress
    checkpoint = progress.get('checkpoint')
    saved = _dict(receipt.get('acceptance_order'))
    saved_effect = _dict(saved.get('effect'))
    if (set(receipt) != {'acceptance_order', 'checkpoint', 'verified_through', 'verified_prefix_sha256'}
            or not _proof_point(checkpoint) or not _int(saved_effect.get('sequence'))
            or any(marker.get(key) != saved.get(key) for key in ('v', 'revision', 'fence_sequence', 'by_sequence'))
            or not _int(effect.get('sequence')) or checkpoint['sequence'] != effect['sequence']
            or not _int(marker.get('verified_through')) or checkpoint['sequence'] > marker['verified_through']
            or checkpoint['sequence'] <= saved_effect['sequence']
            or progress.get('verified_through') != marker['verified_through']
            or not _proof_hash(progress.get('verified_prefix_sha256'))):
        return progress  # proof fails closed against the incompatible working marker
    activation = [e for e in events if e.event_type == 'ACTIVATED']
    if len(activation) != 1 or not _int(activation[0].id):
        return progress
    matches = []
    for event in events:
        if (event.event_type != expected or event.recommendation_id != activation[0].recommendation_id
                or not _int(event.id) or event.id <= activation[0].id):
            continue
        data = _dict(event.event_data)
        if (data.get('mode') == 'NATIVE_BREAKOUT' and data.get('revision') == marker.get('revision')
                and data.get('sequence') == checkpoint['sequence']
                and data.get('venue_ts_ms') == checkpoint['venue_ts_ms']
                and _proof_price(data.get('observation_price')) is not None
                and Decimal(data['observation_price']) == Decimal(checkpoint['price'])):
            matches.append(event)
    if len(matches) != 1:
        return progress
    return {**progress, **receipt}


def paper_activation_horizon_verdict(rec, events):
    """Do not substitute a later EXIT_BATCH marker for missing original proof."""
    revision = getattr(rec, 'native_acceptance_revision', None)
    if not (is_native_spot_paper_revision(revision) and getattr(rec, 'native_order_kind', None) == 'BREAKOUT'
            and getattr(rec, 'native_price_policy', None) == 'WRITTEN_FIXED'
            and getattr(rec, 'asset', None) == 'BTCUSDT' and getattr(rec, 'market', None) == 'Spot'):
        return None
    creates = [e for e in events if e.event_type in ('CREATED_PENDING', 'CREATED_ACTIVE')]
    activations = [e for e in events if e.event_type == 'ACTIVATED']
    progress = _activation_progress(_dict(getattr(rec, 'native_entry_progress', None)), events)
    marker = _dict(progress.get('acceptance_order'))
    effect = _dict(marker.get('effect'))
    if (len(creates) != 1 or creates[0].event_type != 'CREATED_PENDING'
            or creates[0].recommendation_id != rec.id or not _int(creates[0].id)
            or _dict(creates[0].event_data).get('explicit_order_kind') != 'BREAKOUT'):
        return UNAVAILABLE
    if not activations:
        return NOT_PROVED if not marker else UNAVAILABLE
    if len(activations) != 1:
        return UNAVAILABLE
    activated = activations[0]
    data = _dict(activated.event_data)
    cut = _dict(progress.get('cut'))
    fence = _dict(progress.get('sequence_fence'))
    point, first = _dict(fence.get('point')), _dict(cut.get('first_eligible'))
    fence_seq, first_seq = point.get('sequence'), first.get('sequence')
    sequence, horizon, bound_through = data.get('sequence'), data.get('verified_through'), progress.get('bound_through')
    fence_us, first_us = point.get('venue_ts_us'), first.get('venue_ts_us')
    if not all(_int(n) for n in (activated.id, fence_seq, first_seq, sequence, horizon, bound_through,
                                 marker.get('fence_sequence'), marker.get('verified_through'), effect.get('sequence'),
                                 fence_us, first_us, data.get('venue_ts_ms'))):
        return UNAVAILABLE
    if (activated.recommendation_id != rec.id or activated.id <= creates[0].id
            or data.get('mode') != 'NATIVE_BREAKOUT' or data.get('revision') != revision
            or type(cut.get('version')) is not int or cut['version'] != 2
            or cut.get('recommendation_id') != rec.id or cut.get('revision') != revision
            or 'eligible_at_ms' not in cut or cut['eligible_at_ms'] is not None
            or cut.get('series') != {'source': 'binance-spot-individual-trade', 'market': 'Spot',
                                     'symbol': 'BTCUSDT', 'price_type': 'TRADE', 'generation': 0}
            or fence.get('revision') != revision or cut.get('prior') != point
            or not 0 < fence_us <= first_us or point.get('venue_ts_ms') != fence_us // 1000
            or first.get('venue_ts_ms') != first_us // 1000 or data['venue_ts_ms'] < first_us // 1000
            or first_seq != fence_seq + 1 or not first_seq <= sequence <= horizon
            or not first_seq <= bound_through <= horizon
            or type(marker.get('v')) is not int or marker['v'] != 2 or marker.get('by_sequence') is not True
            or marker.get('revision') != revision or marker['fence_sequence'] != fence_seq
            or marker['verified_through'] != horizon or effect.get('event') != 'ACTIVATED'
            or effect['sequence'] != sequence):
        return UNAVAILABLE
    return PROVED


def _proof_point(point):
    """Only a durable, self-consistent individual-trade point can supply a sequence."""
    return (isinstance(point, dict) and all(_int(point.get(k)) for k in ('sequence', 'venue_ts_ms', 'venue_ts_us'))
            and point['venue_ts_us'] > 0 and point['venue_ts_ms'] == point['venue_ts_us'] // 1000
            and _proof_price(point.get('price')) is not None)


def _proof_price(value):
    if not isinstance(value, str) or not re.fullmatch(r'[0-9]{1,20}(?:\.[0-9]{1,12})?', value, re.ASCII):
        return None
    return value if Decimal(value) > 0 else None


def _proof_hash(value):
    return (isinstance(value, str) and len(value) == 64
            and all(c in '0123456789abcdef' for c in value))


def has_recorded_paper_activation_price(rec, events):
    """Native written price lives in the same-revision activation ledger event, not the legacy fill column."""
    matches = [e for e in events if e.event_type == 'ACTIVATED']
    if (len(matches) != 1 or matches[0].recommendation_id != rec.id
            or not is_native_spot_paper_revision(rec.native_acceptance_revision)):
        return False
    data = _dict(matches[0].event_data)
    price = _proof_price(data.get('contract_price'))
    return (price is not None and data.get('mode') == 'NATIVE_BREAKOUT'
            and data.get('revision') == rec.native_acceptance_revision and Decimal(price) == rec.entry)


def paper_acceptance_details(rec, events, verdict):
    """Project exact owner-requested durable paper stages, not venue or process diagnostics.

    A cut binding is not an activation. Do not echo private revision/record IDs, hashes,
    arbitrary JSON or provider text. Inconsistent or mixed state never supplies a sequence.
    """
    unavailable = {'stage': 'UNAVAILABLE'}
    if verdict is None:
        return None
    if verdict not in (NOT_PROVED, PROVED):
        return unavailable
    progress = getattr(rec, 'native_entry_progress', None)
    if progress is None:
        return {'stage': 'NO_FENCE'} if verdict == NOT_PROVED else unavailable
    revision = rec.native_acceptance_revision
    fence = _dict(_dict(progress).get('sequence_fence'))
    point = fence.get('point')
    if fence.get('revision') != revision or not _proof_point(point):
        return unavailable
    fence_seq = point['sequence']
    if progress.keys() == {'sequence_fence'}:
        return {'stage': 'FENCE_ONLY', 'fence': fence_seq} if verdict == NOT_PROVED else unavailable
    cut = _dict(progress.get('cut'))
    first = cut.get('first_eligible')
    bound = progress.get('bound_through')
    series = _dict(cut.get('series'))
    if (type(cut.get('version')) is not int or cut['version'] != 2 or type(cut.get('recommendation_id')) is not int
            or cut['recommendation_id'] != rec.id or cut.get('revision') != revision or cut.get('prior') != point
            or 'eligible_at_ms' not in cut or cut['eligible_at_ms'] is not None
            or type(series.get('generation')) is not int
            or series != {'source': 'binance-spot-individual-trade', 'market': 'Spot',
                          'symbol': 'BTCUSDT', 'price_type': 'TRADE', 'generation': 0}
            or not _proof_point(first) or first['sequence'] != fence_seq + 1 or first['venue_ts_us'] < point['venue_ts_us']
            or not _int(bound) or bound < first['sequence'] or not _proof_hash(progress.get('bound_prefix_sha256'))
            or 'checkpoint' not in progress):
        return unavailable
    details = {'fence': fence_seq, 'first': first['sequence'], 'bound': bound}
    if verdict == NOT_PROVED:
        # For paper BREAKOUT the existing writer does not persist a no-match scan.
        # A pre-effect bind proves the stored prefix only, not later evaluation or no touch.
        if (progress['checkpoint'] is not None or any(k in progress for k in
                ('acceptance_order', 'verified_through', 'verified_prefix_sha256'))):
            return unavailable
        return {'stage': 'CUT_BOUND', **details}
    progress = _activation_progress(progress, events)
    activated = next((event for event in events if event.event_type == 'ACTIVATED'), None)
    data = _dict(getattr(activated, 'event_data', None))
    checkpoint = progress['checkpoint']
    through = data.get('verified_through')
    contract = _proof_price(data.get('contract_price'))
    observed = _proof_price(data.get('observation_price'))
    if (not contract or not observed or not _proof_point(checkpoint)
            or checkpoint['sequence'] != data.get('sequence') or checkpoint['venue_ts_ms'] != data.get('venue_ts_ms')
            or Decimal(checkpoint['price']) != Decimal(observed) or Decimal(contract) != getattr(rec, 'entry', None)
            or through != progress.get('verified_through') or not _proof_hash(progress.get('verified_prefix_sha256'))):
        return unavailable
    return {'stage': 'ACTIVATION_PROVED', **details, 'through': through,
            'activation_sequence': checkpoint['sequence'], 'venue_ms': checkpoint['venue_ts_ms'],
            'contract_price': contract, 'observed_price': observed}
