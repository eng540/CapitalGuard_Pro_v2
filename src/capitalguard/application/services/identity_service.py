"""Layered identity allocation for public references and scoped sequences."""
from __future__ import annotations

from typing import Any
from uuid import uuid4

from sqlalchemy import select, text, update
from sqlalchemy.orm import Session

from capitalguard.infrastructure.db.models.channel_catalog import ChannelCatalog
from capitalguard.infrastructure.db.models.identity import ScopedIdentityCounter


class IdentityService:
    """Allocates opaque public references and transactional human-readable IDs."""

    @staticmethod
    def public_ref(prefix: str) -> str:
        """Return a non-sequential public reference that does not expose row volume."""
        return f"{prefix.upper()}-{uuid4().hex[:26].upper()}"

    @staticmethod
    def _next_value(session: Session, scope_type: str, scope_id: int = 0) -> int:
        """Allocate the next value for a scope; locking also covers first-row creation."""
        if session.bind is not None and session.bind.dialect.name == "postgresql":
            session.execute(
                text("SELECT pg_advisory_xact_lock(hashtext(:scope_key))"),
                {"scope_key": f"capitalguard:{scope_type}:{scope_id}"},
            )
        stmt = (
            select(ScopedIdentityCounter)
            .where(
                ScopedIdentityCounter.scope_type == scope_type,
                ScopedIdentityCounter.scope_id == scope_id,
            )
            .with_for_update()
        )
        counter = session.execute(stmt).scalar_one_or_none()
        if counter is None:
            counter = ScopedIdentityCounter(
                scope_type=scope_type,
                scope_id=scope_id,
                next_value=2,
            )
            session.add(counter)
            session.flush()
            return 1

        allocated = int(counter.next_value)
        session.execute(
            update(ScopedIdentityCounter)
            .where(
                ScopedIdentityCounter.scope_type == scope_type,
                ScopedIdentityCounter.scope_id == scope_id,
            )
            .values(next_value=allocated + 1)
        )
        return allocated

    @classmethod
    def user_identity(cls, session: Session) -> tuple[str, str]:
        return cls.public_ref("USR"), f"USR-{cls._next_value(session, 'USER_CODE'):06d}"

    @classmethod
    def analyst_identity(cls, session: Session) -> tuple[str, str]:
        return cls.public_ref("AN"), f"AN-{cls._next_value(session, 'ANALYST_CODE'):06d}"

    @classmethod
    def ensure_channel_catalog(cls, session: Session, telegram_channel_id: int, title: str | None = None) -> ChannelCatalog:
        """Return the canonical channel row for a Telegram channel."""
        catalog = session.execute(
            select(ChannelCatalog).where(ChannelCatalog.telegram_channel_id == telegram_channel_id)
        ).scalar_one_or_none()
        if catalog:
            if title and not catalog.title:
                catalog.title = title
                session.flush()
            return catalog

        public_ref = cls.public_ref("CH")
        sequence = cls._next_value(session, "CHANNEL_CODE")
        # A catalog row may predate the counter (restored/seeded data):
        # advance past any taken code instead of colliding on insert.
        while session.execute(
                select(ChannelCatalog.id).where(
                    ChannelCatalog.channel_code == f"CH-{sequence:06d}")).first():
            sequence = cls._next_value(session, "CHANNEL_CODE")
        catalog = ChannelCatalog(
            public_ref=public_ref,
            channel_code=f"CH-{sequence:06d}",
            telegram_channel_id=telegram_channel_id,
            title=title,
            is_active=True,
        )
        session.add(catalog)
        session.flush()
        return catalog

    @classmethod
    def recommendation_identity(cls, session: Session, analyst_id: int) -> tuple[str, int]:
        return cls.public_ref("REC"), cls._next_value(session, "ANALYST_RECOMMENDATION", analyst_id)

    @classmethod
    def trade_identity(cls, session: Session, user_id: int) -> tuple[str, int]:
        return cls.public_ref("TRD"), cls._next_value(session, "TRADER_TRADE", user_id)

    @classmethod
    def channel_recommendation_sequence(cls, session: Session, channel_catalog_id: int) -> int:
        return cls._next_value(session, "CHANNEL_RECOMMENDATION", channel_catalog_id)

    @staticmethod
    def display_ref(owner_code: str, kind: str, sequence: int) -> str:
        return f"{owner_code}/{kind}-{int(sequence):06d}"

    @staticmethod
    def attach_identity(entity: Any, public_ref: str, scope_code: str | None, kind: str, sequence: int) -> None:
        """Attach presentation metadata without changing domain lifecycle behavior."""
        setattr(entity, "public_ref", public_ref)
        setattr(entity, "scope_code", scope_code)
        setattr(entity, "scoped_sequence", sequence)
        setattr(entity, "display_ref", IdentityService.display_ref(scope_code, kind, sequence) if scope_code else public_ref)

    @classmethod
    def ensure_channel_ref(cls, session: Session, recommendation_id: int, telegram_channel_id: int):
        """The stable per-channel display identity, allocated atomically once.

        The sequence is the channel face number (``#1234``): assigned at
        first publication enqueue/delivery, never reused (the scoped counter
        never decreases), stable across card edits and event replies.
        """
        from capitalguard.infrastructure.db.models.recommendation_channel_ref import (
            RecommendationChannelRef)

        catalog = cls.ensure_channel_catalog(session, telegram_channel_id)
        ref = session.execute(
            select(RecommendationChannelRef).where(
                RecommendationChannelRef.recommendation_id == recommendation_id,
                RecommendationChannelRef.channel_catalog_id == catalog.id,
            )
        ).scalar_one_or_none()
        if ref is None:
            ref = RecommendationChannelRef(
                recommendation_id=recommendation_id,
                channel_catalog_id=catalog.id,
                channel_sequence=cls.channel_recommendation_sequence(session, catalog.id),
            )
            session.add(ref)
            session.flush()
        return ref

    @classmethod
    def channel_face_identity(cls, session: Session, recommendation_id: int,
                              telegram_channel_id: int, *, message_id: int | None = None,
                              ensure: bool = False) -> dict:
        """Display number + channel name/link for one channel face render.

        Name/link come from the channel record: the public ``t.me/<username>``
        link when the channel has one, else the post link for members once
        the post id is known. Nothing is manufactured from internal ids.
        """
        from capitalguard.infrastructure.db.models.recommendation import Channel
        from capitalguard.infrastructure.db.models.recommendation_channel_ref import (
            RecommendationChannelRef)

        if ensure:
            ref = cls.ensure_channel_ref(session, recommendation_id, telegram_channel_id)
            display_number = ref.channel_sequence
            catalog_title = session.execute(
                select(ChannelCatalog.title).where(
                    ChannelCatalog.id == ref.channel_catalog_id)
            ).scalar_one_or_none()
        else:
            row = session.execute(
                select(RecommendationChannelRef.channel_sequence, ChannelCatalog.title)
                .join(ChannelCatalog,
                      ChannelCatalog.id == RecommendationChannelRef.channel_catalog_id)
                .where(RecommendationChannelRef.recommendation_id == recommendation_id,
                       ChannelCatalog.telegram_channel_id == telegram_channel_id)
            ).first()
            display_number = row[0] if row else None
            catalog_title = row[1] if row else None
        channel = session.execute(
            select(Channel.username, Channel.title).where(
                Channel.telegram_channel_id == telegram_channel_id)
        ).first()
        username = channel[0] if channel else None
        name = (channel[1] if channel else None) or catalog_title
        if username:
            url = f"https://t.me/{str(username).lstrip('@')}"
        elif type(message_id) is int and message_id > 0 and str(telegram_channel_id).startswith("-100"):
            url = f"https://t.me/c/{str(telegram_channel_id)[4:]}/{message_id}"
        else:
            url = None
        return {"display_number": display_number, "channel_name": name, "channel_url": url}
