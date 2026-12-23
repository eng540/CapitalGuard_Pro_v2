"""Resolve the actual channel publication for ordinary Telegram follow links."""
from dataclasses import dataclass

from sqlalchemy import and_, select
from telegram.error import TelegramError

from capitalguard.domain.native_spot_paper import PAPER_REVISION_PREFIX
from capitalguard.infrastructure.db.models import PublicationDelivery, PublishedMessage, Recommendation
from capitalguard.infrastructure.db.plan_projection import scalar_recommendation_projection


@dataclass(frozen=True)
class ScalarPublicationSource:
    recommendation_id: int
    channel_id: int
    message_id: int
    delivery_id: int | None


@dataclass(frozen=True)
class ScalarSourceGrant:
    actor_telegram_id: int
    source: ScalarPublicationSource


def resolve_scalar_source(session, *, delivery_id: int | None = None, rec_id: int | None = None,
                          channel_id: int | None = None, message_id: int | None = None) -> ScalarPublicationSource | None:
    if delivery_id is None and rec_id is None:
        return None
    post, delivery = PublishedMessage, PublicationDelivery
    query = (select(post.recommendation_id, post.telegram_channel_id, post.telegram_message_id, delivery.id)
             .join(Recommendation, Recommendation.id == post.recommendation_id)
             .outerjoin(delivery, and_(delivery.recommendation_id == post.recommendation_id,
                                       delivery.telegram_channel_id == post.telegram_channel_id,
                                       delivery.telegram_message_id == post.telegram_message_id,
                                       delivery.operation.in_(("CREATE", "REPLACE")),
                                       delivery.status == "SENT"))
             .where(post.telegram_channel_id < 0, post.telegram_message_id > 0,
                    Recommendation.is_shadow.is_(False), scalar_recommendation_projection(),
                    (Recommendation.native_acceptance_revision.is_(None)
                     | ~Recommendation.native_acceptance_revision.startswith(PAPER_REVISION_PREFIX))))
    if delivery_id is not None:
        query = query.where(delivery.id == delivery_id)
    if rec_id is not None:
        query = query.where(post.recommendation_id == rec_id)
    if channel_id is not None:
        query = query.where(post.telegram_channel_id == channel_id)
    if message_id is not None:
        query = query.where(post.telegram_message_id == message_id)
    matches = session.execute(query.limit(2)).all()
    if len(matches) == 1:
        return ScalarPublicationSource(*matches[0])
    if matches or (delivery_id is None and message_id is None):
        # Legacy rec-only tokens remain valid when exactly one published
        # post is attributable. They must not guess an origin for a cross-post.
        return None
    # Superseded link: the named delivery/message was the SENT card for
    # one recommendation/channel and a replacement card now stands there.
    # Resolve that channel's current post (same channel scope, membership
    # still checked by the caller); never another channel's post.
    named_query = (select(delivery.recommendation_id, delivery.telegram_channel_id)
                   .where(delivery.operation.in_(("CREATE", "REPLACE")),
                          delivery.status == "SENT", delivery.telegram_channel_id < 0))
    if delivery_id is not None:
        named_query = named_query.where(delivery.id == delivery_id)
    if message_id is not None:
        named_query = named_query.where(delivery.telegram_message_id == message_id)
    if rec_id is not None:
        named_query = named_query.where(delivery.recommendation_id == rec_id)
    if channel_id is not None:
        named_query = named_query.where(delivery.telegram_channel_id == channel_id)
    named = session.execute(named_query.limit(2)).all()
    if len(named) != 1 or (rec_id is not None and named[0][0] != rec_id) or (
            channel_id is not None and named[0][1] != channel_id):
        return None
    return resolve_scalar_source(session, rec_id=named[0][0], channel_id=named[0][1])


async def authorize_scalar_source(session, bot, *, actor_telegram_id: int,
                                  delivery_id: int | None = None, rec_id: int | None = None) -> ScalarSourceGrant | None:
    if type(actor_telegram_id) is not int or actor_telegram_id <= 0:
        return None
    source = resolve_scalar_source(session, delivery_id=delivery_id, rec_id=rec_id)
    if source is None:
        return None
    try:
        member = await bot.get_chat_member(chat_id=source.channel_id, user_id=actor_telegram_id)
    except (TelegramError, TimeoutError, OSError):
        return None
    if getattr(getattr(member, "user", None), "id", None) != actor_telegram_id:
        return None
    status = getattr(member, "status", None)
    if status not in {"creator", "administrator", "member"} and not (status == "restricted" and getattr(member, "is_member", None) is True):
        return None
    if resolve_scalar_source(session, delivery_id=delivery_id, rec_id=rec_id) != source:
        return None
    return ScalarSourceGrant(actor_telegram_id, source)
