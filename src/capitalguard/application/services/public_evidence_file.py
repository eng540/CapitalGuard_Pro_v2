"""Account-free allowlisted read of the existing C recommendation population."""
import re
from datetime import timezone

from sqlalchemy import exists, select

from capitalguard.application.services.authorized_analyst_dossier import _actual_publication
from capitalguard.application.services.summary_contract import (
    BUCKET_CLOSED_MANUAL, BUCKET_CLOSED_STOP, BUCKET_CLOSED_TARGETS,
    analyst_record_scope, summarize_records,
)
from capitalguard.domain.scalar_crossing import scalar_event_clock
from capitalguard.infrastructure.db.models import AnalystProfile, PublicationDelivery, Recommendation, User
from capitalguard.infrastructure.db.models.channel_catalog import ChannelCatalog

CODE = re.compile(r'[A-Z0-9-]{1,40}', re.ASCII)
MAX_COMPLETE_ROWS = 1000
PUBLIC_MIN_MEASURABLE = 30


class PublicFileTooLarge(Exception):
    pass


def _utc(value):
    if value is None:
        return None
    return (value.replace(tzinfo=timezone.utc) if value.tzinfo is None
            else value.astimezone(timezone.utc)).isoformat()


def _price_sources(record):
    observed = set()
    for event in record.events:
        clock = scalar_event_clock(event.event_type, event.event_data or {}) if isinstance(event.event_data, dict) else None
        if (clock and clock['status'] == 'OBSERVED' and clock['market'] == record.market
                and clock['symbol'] == record.asset):
            observed.add((clock['venue'], clock['market'], clock['source']))
    # These are observed lifecycle-print sources, not a claim about every price, a current quote or a fill.
    return [{'venue': venue, 'market': market, 'kind': kind} for venue, market, kind in sorted(observed)]


def public_evidence_file(session, *, analyst_code, channel_code, approved, created_from=None, created_before=None):
    """No membership inference. Grant exact identities, require recorded matching publications."""
    if not CODE.fullmatch(analyst_code) or (channel_code is not None and not CODE.fullmatch(channel_code)):
        return None
    allowed = set(approved.get(analyst_code, ()))
    if not allowed or (channel_code is not None and channel_code not in allowed):
        return None
    codes = [channel_code] if channel_code else sorted(allowed)
    subject = session.execute(select(User.id, AnalystProfile.public_name).join(AnalystProfile).where(
        User.analyst_code == analyst_code, User.is_active.is_(True), AnalystProfile.is_public.is_(True),
    )).one_or_none()
    if subject is None:
        return None
    channels = session.execute(select(ChannelCatalog.channel_code, ChannelCatalog.telegram_channel_id).where(
        ChannelCatalog.channel_code.in_(codes), ChannelCatalog.is_active.is_(True),
    )).all()
    # A stale approval must not silently change the declared cover set.
    if {channel.channel_code for channel in channels} != set(codes):
        return None
    query, _ = analyst_record_scope(subject.id)
    publication = _actual_publication().where(PublicationDelivery.recommendation_id == Recommendation.id,
        PublicationDelivery.telegram_channel_id.in_([channel.telegram_channel_id for channel in channels]))
    query = query.where(exists(publication))
    if created_from is not None:
        query = query.where(Recommendation.created_at >= created_from)
    if created_before is not None:
        query = query.where(Recommendation.created_at < created_before)
    records = list(session.scalars(query.limit(MAX_COMPLETE_ROWS + 1)))
    if len(records) > MAX_COMPLETE_ROWS:
        raise PublicFileTooLarge  # never return a biased truncation
    scope = {'kind': 'channel' if channel_code else 'analyst', 'analyst_code': analyst_code,
             'channel_code': channel_code, 'approved_channel_codes': codes,
             'population': 'EXACT_SENT_CREATE_IN_APPROVED_CHANNELS', 'window_basis': 'RECORD_CREATED_AT_UTC',
             'created_from_inclusive': _utc(created_from), 'created_before_exclusive': _utc(created_before),
             'outside_population': ['UNAPPROVED_OR_UNVERIFIED_PUBLICATION', 'SHADOW', 'PLAN_PROJECTION', 'NATIVE_PAPER']}
    details = []
    result = summarize_records(records, scope=scope, result_rows=details)
    measured = result['outcome']['measurable']
    denominator = measured['count']
    exclusions = {}
    rows = []
    for record, (bucket, amount, basis, reason) in zip(records, details, strict=True):
        if amount is None:
            key = (reason if bucket in {BUCKET_CLOSED_MANUAL, BUCKET_CLOSED_STOP, BUCKET_CLOSED_TARGETS} else bucket)
            exclusions[key] = exclusions.get(key, 0) + 1
        sources = _price_sources(record)
        rows.append({'ref': record.public_ref, 'asset': record.asset, 'side': record.side, 'market': record.market,
                     'state': record.status.value, 'lifecycle_bucket': bucket,
                     'created_at': _utc(record.created_at), 'closed_at': _utc(record.closed_at),
                     'result_pct': format(amount, 'f') if amount is not None else None, 'result_basis': basis,
                     'result_unavailable_reason': reason,
                     'price_source_status': 'POINT_SOURCE_RECORDED' if sources else 'NO_STORED_POINT_SOURCE',
                     'lifecycle_price_sources': sources})
    enough = denominator >= PUBLIC_MIN_MEASURABLE
    return {'contract': 'public_evidence_file_v1', 'method': result['contract'], 'scope': scope,
            'analyst': {'code': analyst_code, 'public_name': subject.public_name},
            'performance': {'received': result['inputs']['received'], 'denominator': denominator,
                            'denominator_basis': 'MEASURABLE_CLOSED_RECORDS', 'exclusions': exclusions,
                            'wins': measured['win'], 'losses': measured['loss'], 'ties': measured['breakeven'],
                            'basis_mix': measured['basis_mix'], 'public_minimum': PUBLIC_MIN_MEASURABLE,
                            'sample_status': 'RATIO_AVAILABLE' if enough else 'INSUFFICIENT_SAMPLE_NO_VERDICT',
                            'win_rate_pct': (format(measured['win_rate_pct'], '.2f') if enough else None)},
            'limits': ['MODEL_PRICE_OUTCOMES_NOT_EXECUTED_FILLS_OR_CAPITAL_RETURN',
                       'POINT_SOURCES_APPLY_ONLY_TO_RECORDED_LIFECYCLE_PRINTS'], 'records': rows}
