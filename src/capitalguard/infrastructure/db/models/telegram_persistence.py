"""Durable PTB persistence rows (2026-12-24: external Redis stopped).

One row per PTB persistence entry, mirroring the former Redis layout
exactly: namespace is bot_data / callback_data / chat_data / user_data /
conversations, entry_key is '' for the two singletons, the chat/user id
for chat/user data, and the conversation name for conversations. Payload
is the same JSON codec text the Redis backend stored, so semantics
(privacy empty-drop, preview stripping) live once in the shared
persistence class and only the storage changes.
"""
from sqlalchemy import Column, DateTime, String, Text, func

from .base import Base


class TelegramPersistenceEntry(Base):
    __tablename__ = "telegram_persistence_entries"

    namespace = Column(String(32), primary_key=True)
    entry_key = Column(String(255), primary_key=True)
    payload = Column(Text, nullable=False)
    updated_at = Column(DateTime(timezone=True), nullable=False,
                        server_default=func.now(), onupdate=func.now())
