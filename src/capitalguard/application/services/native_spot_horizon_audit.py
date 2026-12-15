"""Read-only verdict on the exact committed paper activation, not current market health."""
from capitalguard.domain.native_spot_paper import is_native_spot_paper_revision


PROVED = 'PROVED'
NOT_PROVED = 'NOT_PROVED'
UNAVAILABLE = 'UNAVAILABLE'


def _dict(value):
    return value if isinstance(value, dict) else {}


def _int(value):
    return type(value) is int and value >= 0


def paper_activation_horizon_verdict(rec, events):
    """Do not substitute a later EXIT_BATCH marker for missing original proof."""
    revision = getattr(rec, 'native_acceptance_revision', None)
    if not (is_native_spot_paper_revision(revision) and getattr(rec, 'native_order_kind', None) == 'BREAKOUT'
            and getattr(rec, 'native_price_policy', None) == 'WRITTEN_FIXED'
            and getattr(rec, 'asset', None) == 'BTCUSDT' and getattr(rec, 'market', None) == 'Spot'):
        return None
    creates = [e for e in events if e.event_type in ('CREATED_PENDING', 'CREATED_ACTIVE')]
    activations = [e for e in events if e.event_type == 'ACTIVATED']
    progress = _dict(getattr(rec, 'native_entry_progress', None))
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
