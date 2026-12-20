"""Stage E2 authorized analyst read model, backed by the C result contract."""
from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy import and_, exists, func, or_, select
from telegram.error import TelegramError

from capitalguard.application.services.summary_contract import analyst_record_scope, summarize_records
from capitalguard.domain.entities import UserType
from capitalguard.infrastructure.db.models import AnalystProfile, PublicationDelivery, PublishedMessage, Recommendation, User

MAX_ROWS = 1_000
MAX_CHANNELS = 16
DOSSIER_PROOF_REF = re.compile(r"REC-[A-Z0-9-]{1,36}")


class DossierUnavailable(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class DossierScope:
    market: str
    since: datetime
    until: datetime
    days: int | None

    @classmethod
    def current(cls, market: str, days: int):
        end = datetime.now(timezone.utc)
        return cls(market, end - timedelta(days=days), end, days)

    def payload(self, audience):
        return {'market': self.market, 'created_from_utc': self.since.isoformat(),
                'created_through_utc': self.until.isoformat(), 'days': self.days, 'audience': audience,
                'method': 'summary_c_v1', 'unit': 'PRICE_RETURN_PCT',
                'outside_scope': ['SHADOW', 'STRUCTURED_PLAN', 'NATIVE_PAPER'] +
                (['UNPUBLISHED_OR_NOT_AUTHORIZED'] if audience == 'AUTHORIZED_PUBLISHED' else [])}


def _actor(session, telegram_id):
    user = session.scalar(select(User).where(User.telegram_user_id == telegram_id, User.is_active.is_(True)))
    if user is None:
        raise DossierUnavailable('ACTOR_NOT_ACTIVE')
    return user


def _visible_identities(actor_id):
    return (select(User, AnalystProfile).outerjoin(AnalystProfile, AnalystProfile.user_id == User.id)
            .where(User.user_type == UserType.ANALYST, User.is_active.is_(True),
                   or_(User.id == actor_id, AnalystProfile.is_public.is_(True))))


def _identity(row):
    user, profile = row
    code = user.analyst_code or user.public_ref
    if not code:
        raise DossierUnavailable('ANALYST_NOT_FOUND')
    return {'code': code, 'name': (profile.public_name if profile else None) or user.first_name or code,
            'bio': profile.bio if profile else None}


def directory(session, actor_telegram_id):
    actor = _actor(session, actor_telegram_id)
    query = _visible_identities(actor.id).where(or_(User.analyst_code.is_not(None), User.public_ref.is_not(None)))
    rows = session.execute(query.order_by(User.analyst_code, User.id).limit(201)).all()
    if len(rows) > 200:
        raise DossierUnavailable('SCOPE_TOO_LARGE')
    return [{**_identity(row), 'own': row[0].id == actor.id} for row in rows]


def _direct_subjects(session, actor_id, codes):
    rows = []
    for code in codes:
        # Identity lookup is not a directory list scan; duplicate/ambiguous identities fail closed.
        query = _visible_identities(actor_id).where(or_(User.analyst_code == code, User.public_ref == code))
        matches = session.execute(query.limit(2)).all()
        if len(matches) != 1:
            raise DossierUnavailable('ANALYST_NOT_FOUND')
        rows.append(matches[0])
    if len({r[0].id for r in rows}) != len(rows):
        raise DossierUnavailable('DUPLICATE_ANALYST')
    return rows


def _scope_query(analyst_id, scope, ref=None):
    query, _ = analyst_record_scope(analyst_id)
    query = query.where(func.lower(Recommendation.market) == scope.market.lower(),
                        Recommendation.created_at >= scope.since, Recommendation.created_at <= scope.until)
    return query.where(Recommendation.public_ref == ref) if ref is not None else query


def _actual_publication():
    delivery, post = PublicationDelivery, PublishedMessage
    exact_post = and_(post.recommendation_id == delivery.recommendation_id,
                      post.telegram_channel_id == delivery.telegram_channel_id,
                      post.telegram_message_id == delivery.telegram_message_id)
    return (select(delivery.telegram_channel_id).select_from(delivery).join(post, exact_post)
            .where(delivery.operation == 'CREATE', delivery.status == 'SENT',
                   delivery.telegram_channel_id < 0, delivery.telegram_message_id > 0))


def membership_targets(session, actor_telegram_id, codes, scope, *, published_only=False, ref=None):
    """Plan fresh reads from actual matched posts, without holding a DB session over Telegram I/O."""
    actor = _actor(session, actor_telegram_id)
    subjects = _direct_subjects(session, actor.id, codes)
    channel_ids = set()
    for user, _ in subjects:
        if user.id == actor.id and not published_only and ref is None:
            continue
        candidates = _scope_query(user.id, scope, ref).with_only_columns(Recommendation.id).order_by(None)
        query = (_actual_publication().where(PublicationDelivery.recommendation_id.in_(candidates))
                 .distinct().limit(MAX_CHANNELS + 1))
        channel_ids.update(session.scalars(query))
        if len(channel_ids) > MAX_CHANNELS:
            raise DossierUnavailable('SCOPE_TOO_LARGE')
    return frozenset(channel_ids)


async def verified_memberships(bot, actor_id, channels):
    if not channels:
        return frozenset()
    if bot is None:
        raise DossierUnavailable('MEMBERSHIP_UNAVAILABLE')
    slots = asyncio.Semaphore(4)

    async def check(channel):
        async with slots:
            try:
                member = await asyncio.wait_for(bot.get_chat_member(chat_id=channel, user_id=actor_id), timeout=2.5)
            except (TelegramError, TimeoutError, OSError):
                raise DossierUnavailable('MEMBERSHIP_UNAVAILABLE') from None
            if getattr(getattr(member, 'user', None), 'id', None) != actor_id:
                return None  # no evidence about the requesting actor
            status = getattr(member, 'status', None)
            if status in {'creator', 'administrator', 'member'}:
                return True
            if status in {'left', 'kicked'}:
                return False
            if status == 'restricted':
                is_member = getattr(member, 'is_member', None)
                return is_member if type(is_member) is bool else None
            return None

    ordered = sorted(channels)
    decisions = await asyncio.gather(*map(check, ordered), return_exceptions=True)
    if any(type(decision) is not bool for decision in decisions):
        # Even with a positive answer for a different channel, do not quietly shrink
        # the authorized population and present it as a comparable complete result.
        raise DossierUnavailable('MEMBERSHIP_UNAVAILABLE')
    return frozenset(channel for channel, allowed in zip(ordered, decisions, strict=True) if allowed)



def _permitted_rows(session, subject_id, scope, *, channels, own, ref):
    query = _scope_query(subject_id, scope, ref)
    if not own:
        authorized_post = (_actual_publication().where(PublicationDelivery.recommendation_id == Recommendation.id,
                                                     PublicationDelivery.telegram_channel_id.in_(channels)))
        query = query.where(exists(authorized_post))  # fresh exact publication check; never a catalog ref or access by URL
    records = list(session.scalars(query.limit(MAX_ROWS + 1)))
    if len(records) > MAX_ROWS:
        raise DossierUnavailable('SCOPE_TOO_LARGE')
    return records


def _date(value):
    return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).isoformat() if value else None


def _display_rows(records, details, proof_ids):
    result = []
    for rec, (bucket, value, basis, reason) in zip(records, details, strict=True):
        result.append({'ref': rec.public_ref, 'proof_link': bool(rec.public_ref and rec.id in proof_ids), 'asset': rec.asset, 'side': rec.side, 'state': rec.status.value,
                       'lifecycle_bucket': bucket, 'created_at': _date(rec.created_at), 'closed_at': _date(rec.closed_at),
                       'remaining_pct': str(rec.open_size_percent) if rec.status.value == 'ACTIVE' else None,
                       'result_pct': format(value, 'f') if isinstance(value, Decimal) else None,
                       'basis': basis, 'unavailable_reason': reason})
    return result


def read_authorized(session, actor_telegram_id, codes, scope, *, channels, published_only=False, ref=None,
                    comparison_context=False, explain_code=None):
    actor = _actor(session, actor_telegram_id)  # recheck after member lookup
    subjects = _direct_subjects(session, actor.id, codes)
    reports = []
    for user, profile in subjects:
        own = user.id == actor.id and not published_only and ref is None
        declared_scope = scope.payload('OWN_AUTHORIZED' if own else 'AUTHORIZED_PUBLISHED')
        records = _permitted_rows(session, user.id, scope, channels=channels, own=own, ref=ref)
        if ref is not None and len(records) != 1:
            raise DossierUnavailable('PROOF_NOT_FOUND')
        details: list[Any] = []
        summary = summarize_records(records, scope=declared_scope,
                                    result_rows=details if not published_only or comparison_context else None)
        measured = summary['outcome']['measurable']
        excluded = {k: n for k, n in summary['inputs']['breakdown'].items() if n and k not in
                    {'closed_targets', 'closed_stop', 'closed_manual'}}
        excluded.update(summary['outcome']['not_measurable'])
        report = {'analyst': _identity((user, profile)), 'scope': declared_scope, 'received': summary['inputs']['received'],
                  'denominator': measured['count'], 'wins': measured['win'], 'losses': measured['loss'],
                  'breakeven': measured['breakeven'], 'win_rate_pct': measured['win_rate_pct'],
                  'basis_mix': measured['basis_mix'], 'denominator_exclusions': excluded}
        if not published_only:
            # Owner-only dossier access is not proof authorization. Do not advertise a
            # proof link on an unpublished private row; even a published link rechecks
            # the exact viewer/channel at the proof endpoint on every load.
            proof_ids = {record.id for record in records}
            if own and proof_ids:
                proof_ids = set(session.scalars(_actual_publication().with_only_columns(
                    PublicationDelivery.recommendation_id).where(PublicationDelivery.recommendation_id.in_(proof_ids))))
            report['recommendations'] = _display_rows(records, details, proof_ids)
        if comparison_context and published_only:
            eligible = next(((rec, result) for rec, result in reversed(list(zip(records, details, strict=True)))
                             if result[1] is not None and rec.status.value == 'CLOSED'
                             and DOSSIER_PROOF_REF.fullmatch(rec.public_ref or '')), None)
            report['evidence_available'] = eligible is not None
            # Keep the exact ordered population and measurement inputs local to Core.
            report['_comparison_population'] = [(rec.id, rec.public_ref, rec.asset, rec.side, rec.status.value,
                                                  _date(rec.created_at), _date(rec.closed_at), result)
                                                 for rec, result in zip(records, details, strict=True)]
            if explain_code == report['analyst']['code']:
                report['_comparison_evidence'] = (_display_rows([eligible[0]], [eligible[1]], {eligible[0].id})[0]
                                                   if eligible else None)
        reports.append(report)
    return reports
