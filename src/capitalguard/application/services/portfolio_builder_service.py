"""بنّاء المحفظة الشخصية: any analyzed recommendation, from any canonical channel, one press into the
personal portfolio - within the purity of the channel record.

Phase definition (owner, 2026-12-15, من خطة v5 المعتمدة): «بنّاء المحفظة الشخصية (أي توصية من أي قناة
متاحة للتحليل ضمن نقاء سجل القناة)».

Two rules this service is built around:
- ONE creation path: adding to the portfolio goes through the single creation hinge
  (CreationService.create_watch_from_review_async) with a reading reconstructed from the signal's own
  stored fields. No new writer, no parallel engine.
- Channel-record purity: the add writes the user's own rows only (UserTrade and its events). Nothing is
  written to the channel's historical record (signals, events, replay runs, counters) - the test suite
  proves the record byte-identical after an add.

This module is the read side (browse) plus the reading reconstruction. The write side stays in the hinge;
the Telegram handler calls it.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import and_, func, select

from capitalguard.infrastructure.db.models import ChannelCatalog, HistoricalSignal, HistoricalSignalEvent

from .historical_signal_query_service import outside_public_channel_preview

BROWSE_LIMIT = 10          # newest analyzed signals shown per channel page (counts-only bound)
MAX_CHANNELS = 20          # channels listed per command page


def _hit_target_indices(events) -> set[int]:
    return {int(e.event_type[2:]) for e in events if e.event_type.startswith("TP") and e.event_type[2:].isascii() and e.event_type[2:].isdigit()}


def simulation_state(events, total_targets: int) -> str:
    """The engine's own terminal rule, read from the stored events: CLOSED_STOP / CLOSED_TARGETS /
    ACTIVE_POSITION / PENDING_ORDER / NOT_RUN (no events at all)."""
    if not events:
        return "NOT_RUN"
    if any(e.event_type == "SL" for e in events):
        return "CLOSED_STOP"
    if total_targets > 0 and len(_hit_target_indices(events)) >= total_targets:
        return "CLOSED_TARGETS"
    if _hit_target_indices(events) or any(e.event_type == "ACTIVATED" for e in events):
        return "ACTIVE_POSITION"
    return "PENDING_ORDER"


class PortfolioBuilderService:
    """Read-only browse over canonical channels and their analyzed signals, plus the reading reconstruction."""

    def list_channels(self, session) -> list[dict]:
        """Active canonical channels with their analyzed-signal counts, most analyzed first."""
        rows = session.execute(
            select(ChannelCatalog, func.count(HistoricalSignal.id))
            .outerjoin(HistoricalSignal, and_(HistoricalSignal.channel_catalog_id == ChannelCatalog.id,
                                              outside_public_channel_preview()))
            .where(ChannelCatalog.is_active.is_(True))
            .group_by(ChannelCatalog.id)
            .order_by(func.count(HistoricalSignal.id).desc(), ChannelCatalog.id)
            .limit(MAX_CHANNELS)
        ).all()
        return [
            {
                "catalog_id": catalog.id,
                "code": catalog.channel_code or str(catalog.telegram_channel_id),
                "title": catalog.title or "قناة",
                "telegram_channel_id": catalog.telegram_channel_id,
                "signal_count": int(count),
            }
            for catalog, count in rows
        ]

    def get_channel(self, session, code: str) -> ChannelCatalog | None:
        code = str(code or "").strip()
        if not code:
            return None
        q = select(ChannelCatalog).where(ChannelCatalog.is_active.is_(True))
        catalog = session.execute(q.where(ChannelCatalog.channel_code == code)).scalars().first()
        if catalog is None and len(code) <= 20 and code.lstrip("-").isdecimal():
            catalog = session.execute(
                q.where(ChannelCatalog.telegram_channel_id == int(code))
            ).scalars().first()
        return catalog

    def list_signals(self, session, catalog: ChannelCatalog, *, limit: int = BROWSE_LIMIT) -> list[dict]:
        """The newest analyzed signals of one channel with their simulation state, newest first."""
        signals = session.execute(
            select(HistoricalSignal)
            .where(HistoricalSignal.channel_catalog_id == catalog.id, outside_public_channel_preview())
            .order_by(HistoricalSignal.id.desc())
            .limit(limit)
        ).scalars().all()
        out = []
        for signal in signals:
            events = (
                session.query(HistoricalSignalEvent)
                .filter(HistoricalSignalEvent.signal_id == signal.id)
                .order_by(HistoricalSignalEvent.event_timestamp, HistoricalSignalEvent.id)
                .all()
            )
            targets = list(signal.targets or [])
            out.append({
                "signal_id": signal.id,
                "asset": signal.asset,
                "side": signal.side,
                "entry": signal.entry,
                "decision_timestamp": signal.decision_timestamp,
                "state": simulation_state(events, len(targets)),
                "hit_targets": len(_hit_target_indices(events)),
                "total_targets": len(targets),
            })
        return out

    def get_signal_for_add(self, session, signal_id: int) -> HistoricalSignal | None:
        return session.scalar(select(HistoricalSignal).where(
            HistoricalSignal.id == signal_id, outside_public_channel_preview(),
        ))

    @staticmethod
    def reading_from_signal(signal: HistoricalSignal) -> dict:
        """Reconstruct the hinge's reading shape from the signal's own stored fields - nothing inferred,
        nothing added. The stored values are what the channel's analysis validated."""
        return {
            "asset": signal.asset,
            "side": signal.side,
            "entry": signal.entry,
            "stop_loss": signal.stop_loss,
            "targets": [
                {"price": t.get("price"), "close_percent": t.get("close_percent", 100)}
                for t in (signal.targets or [])
            ],
            "market": signal.market,
        }

    @staticmethod
    def channel_info_from_signal(signal: HistoricalSignal, catalog: ChannelCatalog | None) -> dict | None:
        # telegram_channel_id lives on the evidence and the catalog, not on the signal; the browse is
        # per-catalog, so the catalog's id is the channel id (evidence carries the same id for these rows).
        tg_id = catalog.telegram_channel_id if catalog else None
        if tg_id is None:
            return None
        return {"id": int(tg_id), "title": (catalog.title if catalog else None) or "المصدر"}
