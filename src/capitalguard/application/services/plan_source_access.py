"""Source-specific read authorization for linked PLAN monitors.

Publication proves a destination, never the pressing actor's membership. The
CREATE delivery identifier selects a source; it is not an access credential.
"""
import logging
from dataclasses import dataclass

from sqlalchemy import and_, select
from sqlalchemy.exc import SQLAlchemyError
from telegram.error import TelegramError

from capitalguard.domain.entry_plan import reviewed_plan_terms
from capitalguard.infrastructure.db.models import PublicationDelivery, PublishedMessage, Recommendation
from capitalguard.infrastructure.observability.swallow import log_swallowed

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class PlanPublicationSource:
    delivery_id: int
    recommendation_id: int
    channel_id: int
    message_id: int


@dataclass(frozen=True)
class PlanSourceGrant:
    actor_telegram_id: int
    source: PlanPublicationSource


def carries_plan(row) -> bool:
    terms = getattr(row, 'entry_plan_terms', None)
    return getattr(row, 'native_order_kind', None) == 'PLAN' or type(terms) in (dict, list, str, int, float, bool)


def resolve_plan_source(session, delivery_id: int | None = None, *, message_scope: tuple[int, int, int] | None = None):
    """Find precisely one live published CREATE for the designated source (read only)."""
    if message_scope is None and (type(delivery_id) is not int or delivery_id <= 0):
        return None
    if message_scope is not None:
        rec_id, channel_id, message_id = message_scope
        if any(type(x) is not int for x in message_scope) or rec_id <= 0 or channel_id >= 0 or message_id <= 0:
            return None
    delivery = PublicationDelivery
    same_post = and_(PublishedMessage.recommendation_id == delivery.recommendation_id,
                     PublishedMessage.telegram_channel_id == delivery.telegram_channel_id,
                     PublishedMessage.telegram_message_id == delivery.telegram_message_id)
    query = (select(delivery.id, delivery.recommendation_id, delivery.telegram_channel_id, delivery.telegram_message_id,
                    Recommendation.native_order_kind, Recommendation.native_acceptance_revision, Recommendation.entry_plan_terms)
             .join(Recommendation, Recommendation.id == delivery.recommendation_id)
             .join(PublishedMessage, same_post)
             .where(delivery.operation == 'CREATE', delivery.status == 'SENT', delivery.telegram_channel_id < 0,
                    delivery.telegram_message_id > 0, Recommendation.is_shadow.is_(False),
                    Recommendation.native_order_kind == 'PLAN'))
    if delivery_id is not None:
        query = query.where(delivery.id == delivery_id)
    if message_scope is not None:
        query = query.where(delivery.recommendation_id == rec_id, delivery.telegram_channel_id == channel_id,
                            delivery.telegram_message_id == message_id)
    try:
        rows = session.execute(query.limit(2)).all()
    except SQLAlchemyError as exc:
        log_swallowed(log, 'plan_source_access:publication', exc, level=logging.DEBUG)
        return None
    if len(rows) != 1:
        return None
    did, rid, cid, mid, kind, revision, terms = rows[0]
    return PlanPublicationSource(did, rid, cid, mid) if reviewed_plan_terms(kind, revision, terms) else None


async def authorize_plan_source(session, bot, *, actor_telegram_id: int, delivery_id: int | None = None,
                                message_scope: tuple[int, int, int] | None = None,
                                expected_recommendation_id: int | None = None,
                                expected_channel_id: int | None = None) -> PlanSourceGrant | None:
    """No cache or generic subscription: get the authenticated actor's membership at this source."""
    if type(actor_telegram_id) is not int or actor_telegram_id <= 0:
        return None
    source = resolve_plan_source(session, delivery_id, message_scope=message_scope)
    if (source is None or (expected_recommendation_id is not None and source.recommendation_id != expected_recommendation_id)
            or (expected_channel_id is not None and source.channel_id != expected_channel_id)):
        return None
    try:
        member = await bot.get_chat_member(chat_id=source.channel_id, user_id=actor_telegram_id)
    except (TelegramError, TimeoutError, OSError) as exc:
        log_swallowed(log, 'plan_source_access:membership', exc, level=logging.DEBUG)
        return None
    if getattr(getattr(member, 'user', None), 'id', None) != actor_telegram_id:
        return None
    status = getattr(member, 'status', None)
    if (status not in {'creator', 'administrator', 'member'}
            and not (status == 'restricted' and getattr(member, 'is_member', None) is True)):
        return None
    if resolve_plan_source(session, source.delivery_id, message_scope=message_scope) != source:
        return None
    return PlanSourceGrant(actor_telegram_id, source)
