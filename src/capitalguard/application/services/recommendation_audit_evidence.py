"""Versioned recommendation terms, recorded only by the existing lifecycle owner."""
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import select

from capitalguard.infrastructure.db.models import RecommendationEvent
from capitalguard.infrastructure.market.market_venue import canonical_market

SCHEMA = 1
ELIGIBLE = "RECOMMENDATION_AUDIT_ELIGIBLE"
AMENDED = "RECOMMENDATION_AUDIT_AMENDED"
VENUE = "BINANCE"
PRICE_BASIS = "TRADE_PRICE"


def _scalar(value):
    if isinstance(value, Decimal):
        return format(value.normalize(), 'f')
    return getattr(value, 'value', value)


def effective_terms(rec):
    """Stable JSON form for comparison after a fresh load and commit."""
    keys = ('asset', 'side', 'entry', 'stop_loss', 'order_type', 'exit_strategy',
            'profit_stop_active', 'profit_stop_mode', 'profit_stop_price',
            'profit_stop_trailing_value', 'profit_stop_trailing_unit',
            'break_even_after_profit_pct', 'break_even_buffer', 'leverage_x')
    terms = {key: _scalar(getattr(rec, key)) for key in keys}
    terms['targets'] = [
        {'price': _scalar(Decimal(str(target['price']))),
         'close_percent': _scalar(Decimal(str(target.get('close_percent') or 0)))}
        for target in rec.targets
    ]
    terms['market'] = canonical_market(rec.market)
    return terms


def _version_rows(session, rec_id):
    return session.scalars(select(RecommendationEvent).where(
        RecommendationEvent.recommendation_id == rec_id,
        RecommendationEvent.event_type.in_((ELIGIBLE, AMENDED)),
    ).order_by(RecommendationEvent.id)).all()


def stage_latch_release(session, rec):
    """Called under the same row lock and transaction as the existing legacy handoff."""
    if not rec.is_shadow:
        return
    rec.is_shadow = False
    if rec.native_order_kind is not None or _version_rows(session, rec.id):
        return
    # Recovery of a row created before this code was installed must not be a
    # fabricated original acceptance. The caller verifies the creation marker.
    created = session.scalars(select(RecommendationEvent).where(
        RecommendationEvent.recommendation_id == rec.id,
        RecommendationEvent.event_type.in_(("CREATED_PENDING", "CREATED_ACTIVE")),
    )).all()
    if len(created) != 1 or (created[0].event_data or {}).get('recommendation_audit_schema') != SCHEMA:
        return
    session.add(RecommendationEvent(recommendation_id=rec.id, event_type=ELIGIBLE, event_data={
        'schema': SCHEMA, 'revision': 1, 'public_ref': rec.public_ref,
        'created_event_id': created[0].id,
        'effective_at': datetime.now(timezone.utc).isoformat(),
        'venue': VENUE, 'price_basis': PRICE_BASIS, 'terms': effective_terms(rec),
        'status': _scalar(rec.status), 'remaining': _scalar(rec.open_size_percent),
    }))


def stage_terms_amendment(session, rec, before, cause):
    """Part of a locked live amendment. No writes or guessed past for older rows."""
    if rec.is_shadow or rec.native_order_kind is not None:
        return
    rows = _version_rows(session, rec.id)
    if not rows or rows[0].event_type != ELIGIBLE:
        return
    last = rows[-1].event_data or {}
    after = effective_terms(rec)
    if before == after:
        return
    session.add(RecommendationEvent(recommendation_id=rec.id, event_type=AMENDED, event_data={
        'schema': SCHEMA, 'revision': len(rows) + 1, 'previous_event_id': rows[-1].id,
        'public_ref': rec.public_ref, 'effective_at': datetime.now(timezone.utc).isoformat(),
        'previous_terms_match': last.get('terms') == before,
        'terms': after, 'cause': cause,
    }))


def reconstruct_initial_terms(rec, events):
    """Return original boundary and terms, or a stable no-write refusal reason.

    Until segmented replay is possible, a documented amendment is retained as
    evidence but not treated as permission to skip the preceding gap.
    """
    origins = [e for e in events if e.event_type == ELIGIBLE]
    if not origins:
        return None, 'ORIGINAL_BOUNDARY_AND_LEVELS_UNPROVEN'
    if len(origins) != 1:
        return None, 'CONFLICTING_ORIGINAL_EVIDENCE'
    origin = origins[0]
    data = origin.event_data or {}
    if (data.get('schema') != SCHEMA or data.get('revision') != 1
            or not rec.public_ref or data.get('public_ref') != rec.public_ref
            or origin.recommendation_id != rec.id):
        return None, 'CONFLICTING_ORIGINAL_EVIDENCE'
    initial = [e for e in events if e.event_type in ('CREATED_ACTIVE', 'CREATED_PENDING')]
    if (len(initial) != 1 or initial[0].id != data.get('created_event_id')
            or initial[0].id >= origin.id
            or initial[0].recommendation_id != rec.id
            or (initial[0].event_data or {}).get('recommendation_audit_schema') != SCHEMA):
        return None, 'ORIGINAL_CREATION_LINK_UNPROVEN'
    try:
        start = datetime.fromisoformat(data['effective_at'])
        if start.utcoffset() is None:
            raise ValueError
    except (TypeError, KeyError, ValueError):
        return None, 'ORIGINAL_BOUNDARY_UNPROVEN'
    if data.get('venue') != VENUE or data.get('price_basis') != PRICE_BASIS:
        return None, 'ORIGINAL_PRICE_SOURCE_UNPROVEN'
    if any(e.id not in {initial[0].id, origin.id} for e in events):
        return None, 'UNRECONCILED_AMENDMENT_OR_LIFECYCLE_HISTORY'
    if (data.get('terms') != effective_terms(rec) or data.get('status') != _scalar(rec.status)
            or data.get('remaining') != _scalar(rec.open_size_percent)
            or initial[0].event_type != f"CREATED_{data.get('status')}"):
        return None, 'ORIGINAL_TERMS_OR_STATE_CONFLICT'
    return (start.astimezone(timezone.utc), data['terms'], origin.id), None
