"""One durable scheduled-backup checkpoint, independent of Core process uptime."""
from sqlalchemy import BigInteger, Column, Integer, String
from .base import Base


class BackupSchedule(Base):
    __tablename__ = 'backup_schedule'

    id = Column(Integer, primary_key=True)
    due_epoch = Column(BigInteger, nullable=False)
    last_notice_kind = Column(String(24), nullable=True)
    lease_token = Column(String(32), nullable=True)
    lease_until = Column(BigInteger, nullable=True)
    delivered_epoch = Column(BigInteger, nullable=True)
