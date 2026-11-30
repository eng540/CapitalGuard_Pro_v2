"""A user's request for a higher role (analyst). Append-only history: a decided row is never changed again."""
from sqlalchemy import BigInteger, Column, DateTime, ForeignKey, Index, Integer, String, text, func

from .base import Base


class RoleRequest(Base):
    __tablename__ = "role_requests"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    requested_role = Column(String(16), nullable=False, default="ANALYST", server_default="ANALYST")
    status = Column(String(16), nullable=False, default="PENDING", server_default="PENDING")  # PENDING APPROVED REJECTED CANCELED
    note = Column(String(200), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    decided_at = Column(DateTime(timezone=True), nullable=True)
    decided_by_telegram_id = Column(BigInteger, nullable=True)
    decision_note = Column(String(200), nullable=True)
    admin_chat_id = Column(BigInteger, nullable=True)  # where the admin notice went (to edit it after the decision)
    admin_message_id = Column(BigInteger, nullable=True)

    __table_args__ = (
        # One open request per user, enforced by the database and not only by the handler.
        Index(
            "uq_role_requests_one_pending_per_user", "user_id", unique=True,
            postgresql_where=text("status = 'PENDING'"), sqlite_where=text("status = 'PENDING'"),
        ),
    )
