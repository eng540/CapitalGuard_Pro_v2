from enum import Enum

from sqlalchemy import BigInteger, Column, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint, func
from sqlalchemy.orm import relationship

from .base import Base, JSON_TYPE


class PublicationDeliveryStatus(str, Enum):
    PENDING = "PENDING"
    PROCESSING = "PROCESSING"
    SENT = "SENT"
    RETRY = "RETRY"
    FAILED = "FAILED"


class PublicationDeliveryOperation(str, Enum):
    CREATE = "CREATE"
    UPDATE = "UPDATE"
    REPLY = "REPLY"
    CLOSE = "CLOSE"
    FOLLOWER_NOTICE = "FOLLOWER_NOTICE"
    # Replacement card after edit-failure bound / deleted-card repair, and
    # the exhaustion/unconfirmed alarm to analyst+owner (outputs-C).
    REPLACE = "REPLACE"
    DELIVERY_ALERT = "DELIVERY_ALERT"


class PublicationDelivery(Base):
    __tablename__ = "publication_deliveries"

    id = Column(Integer, primary_key=True)
    # Nullable since outputs-C: a private financial notice for a personal
    # trade with no source recommendation lives in this same durable box
    # (user_trade_id set, recommendation_id NULL) — no parallel inbox.
    recommendation_id = Column(
        Integer,
        ForeignKey("recommendations.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    user_trade_id = Column(
        Integer,
        ForeignKey("user_trades.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    telegram_channel_id = Column(BigInteger, nullable=False)
    operation = Column(String(16), nullable=False, default=PublicationDeliveryOperation.CREATE.value)
    status = Column(String(16), nullable=False, default=PublicationDeliveryStatus.PENDING.value, index=True)
    idempotency_key = Column(String(255), nullable=False, unique=True)
    telegram_message_id = Column(BigInteger, nullable=True)
    attempts = Column(Integer, nullable=False, default=0, server_default="0")
    next_attempt_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), index=True)
    last_error = Column(Text, nullable=True)
    payload_json = Column(JSON_TYPE, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())
    sent_at = Column(DateTime(timezone=True), nullable=True)
    # Outputs E: the recipient's own read action in «تنبيهاتي» stamps this;
    # never inferred from sending or from opening the page.
    read_at = Column(DateTime(timezone=True), nullable=True)

    recommendation = relationship("Recommendation", back_populates="publication_deliveries")

    __table_args__ = (
        Index(
            "ix_publication_deliveries_retry_queue",
            "status",
            "next_attempt_at",
        ),
        # The 15-second maintenance sweep filters operation+status and
        # orders by id; without this it scans a SENT ledger that only
        # grows. (status, updated_at) serves stale-PROCESSING recovery.
        Index(
            "ix_publication_deliveries_operation_status_id",
            "operation",
            "status",
            "id",
        ),
        Index(
            "ix_publication_deliveries_status_updated",
            "status",
            "updated_at",
        ),
    )
