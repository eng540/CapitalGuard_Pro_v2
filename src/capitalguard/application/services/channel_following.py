"""Per-account channel following; never changes an existing trade or alert."""
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from capitalguard.infrastructure.db.models import WatchedChannel


class StaleChannelFollowing(ValueError):
    pass


def get_channel_following(session: Session, actor_id: int, channel_telegram_id: int, *, lock: bool = False):
    query = select(WatchedChannel).where(WatchedChannel.user_id == actor_id,
                                         WatchedChannel.telegram_channel_id == channel_telegram_id)
    return session.execute(query.with_for_update() if lock else query).scalar_one_or_none()


def _view(row: WatchedChannel) -> dict:
    modified = row.updated_at or row.created_at
    version = modified.replace(tzinfo=modified.tzinfo or timezone.utc).astimezone(timezone.utc).isoformat() if modified else "legacy"
    return {"id": row.id, "title": row.channel_title, "following": bool(row.is_active), "version": version}


def list_channel_following(session: Session, actor_id: int, after_id: int = 0, limit: int = 50) -> dict:
    rows = session.execute(select(WatchedChannel).where(
        WatchedChannel.user_id == actor_id, WatchedChannel.id > after_id,
    ).order_by(WatchedChannel.id).limit(limit + 1)).scalars().all()
    return {"items": [_view(row) for row in rows[:limit]], "next_after_id": rows[limit-1].id if len(rows) > limit else None}


def set_channel_following(session: Session, actor_id: int, watch_id: int, following: bool, expected_version: str) -> dict | None:
    row = session.execute(select(WatchedChannel).where(
        WatchedChannel.id == watch_id, WatchedChannel.user_id == actor_id,
    ).with_for_update()).scalar_one_or_none()
    if row is None:
        return None
    current = _view(row)
    if current["following"] == following:
        return current
    if current["version"] != expected_version:
        raise StaleChannelFollowing()
    row.is_active = following
    row.updated_at = datetime.now(timezone.utc)
    return _view(row)
