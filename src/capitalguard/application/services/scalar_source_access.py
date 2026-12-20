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
                                       delivery.operation == "CREATE", delivery.status == "SENT"))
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
    # Legacy rec-only tokens remain valid when exactly one published post is
    # attributable. They must not guess an origin for a cross-post.
    return ScalarPublicationSource(*matches[0]) if len(matches) == 1 else None


def system_forward_source(session, *, channel_id: int, message_id: int) -> tuple[bool, ScalarPublicationSource | None]:
    """Recognize a system post by exact Telegram coordinates, without granting access.

    A known legacy or ambiguous publication stays out of external intake even when
    there is no uniquely bound, confirmed scalar CREATE available for comparison.
    """
    if type(channel_id) is not int or type(message_id) is not int or channel_id >= 0 or message_id <= 0:
        return False, None
    post, delivery = PublishedMessage, PublicationDelivery
    rows = session.execute(select(post.recommendation_id, delivery.id).outerjoin(delivery, and_(
        delivery.recommendation_id == post.recommendation_id,
        delivery.telegram_channel_id == post.telegram_channel_id,
        delivery.telegram_message_id == post.telegram_message_id,
        delivery.operation == "CREATE", delivery.status == "SENT", delivery.sent_at.is_not(None),
    )).where(post.telegram_channel_id == channel_id, post.telegram_message_id == message_id).limit(2)).all()
    if len(rows) != 1 or rows[0][1] is None:
        return bool(rows), None
    recommendation_id, delivery_id = rows[0]
    return True, resolve_scalar_source(session, delivery_id=delivery_id, rec_id=recommendation_id,
                                       channel_id=channel_id, message_id=message_id)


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
