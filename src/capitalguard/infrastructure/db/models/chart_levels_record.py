"""Isolated record of an image-only chart-levels reading (lab review chats only).

Levels live ONLY inside one JSON blob. There are deliberately no entry / stop_loss / target columns or keys:
nothing downstream (active triggers, replay, scoring, card building for signals) can read this as a trade."""
from sqlalchemy import BigInteger, Column, DateTime, Integer, String, UniqueConstraint, func

from .base import Base, JSON_TYPE


class ChartLevelsRecord(Base):
    __tablename__ = "chart_levels_records"

    id = Column(Integer, primary_key=True)
    record_type = Column(String(16), nullable=False, default="CHART_LEVELS", server_default="CHART_LEVELS")
    chat_id = Column(BigInteger, nullable=False)
    message_id = Column(BigInteger, nullable=True)
    telegram_user_id = Column(BigInteger, nullable=True)
    levels_blob = Column(JSON_TYPE, nullable=False)  # {"asset":..,"levels":[{price,role,level_class}],"independent_routes":..}
    plausibility_blob = Column(JSON_TYPE, nullable=True)  # status/reference/market/geometry/out_of_band, text only
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())

    # One record per delivered message: a redelivered or re-forwarded image never writes a second one (reviewer MEDIUM 3).
    __table_args__ = (UniqueConstraint("chat_id", "message_id", name="uq_chart_levels_records_chat_message"),)
