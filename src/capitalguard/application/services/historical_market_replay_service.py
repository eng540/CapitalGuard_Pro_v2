# --- START OF FILE src/capitalguard/application/services/historical_market_replay_service.py ---

from __future__ import annotations

import hashlib
import contextlib
import contextvars
import logging
import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Iterable
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from capitalguard.domain.coverage import CoverageStatus, HistoricalCoverage, calculate_historical_coverage, interval_delta
from capitalguard.domain.simulation_clock import SimulationClock
from capitalguard.infrastructure.market.intra_candle_resolver import IntraCandleResolver
from capitalguard.infrastructure.db.models import (
    HistoricalMarketEvidence,
    HistoricalReplayRun,
    HistoricalRecommendationDraft,
    HistoricalSignal,
    HistoricalSignalEvent,
    HistoricalSignalMaterialization,
    HistoricalForwardReceipt,
    HistoricalSignalEvidence,
)

from .adaptive_historical_replay import AdaptiveHistoricalReplayPlanner, LifecycleState
from .historical_replay_decision_service import HistoricalReplayDecisionAuthority
from .historical_replay_version import REPLAY_POLICY_VERSION, REPLAY_VERSION
from .historical_signal_service import (
    HistoricalSignalService, HistoricalSignalValidationError, HistoricalValidationReason,
)


NO_EVIDENCE_REASON = "Historical candle provider returned no evidence"


# The immediate-execution switch lives in entry_zones.IMMEDIATE_EXECUTION_ENABLED (one switch for the replay and the zones model).


# Owner decision 63547638 (register D29): a pending order that is not filled within this time of the post expires: no trade,
# no events, no P/L. One named constant, easy to change.


def entry_is_immediate(direction: str, entry, reference_price) -> bool:
    d = str(direction or "").upper()
    from . import entry_zones as _ez
    if not _ez.IMMEDIATE_EXECUTION_ENABLED or entry is None or reference_price is None:
        return False
    return (d == "LONG" and entry >= reference_price) or (d == "SHORT" and entry <= reference_price)


def entry_reached(direction: str, entry, reference_price, *, high, low) -> bool:
    """Has this candle range reached the pending entry from the decision-price
    side? Delegates to the one activation contract shared with live ticks."""
    from .activation_contract import entry_touched
    return entry_touched(direction, "LIMIT", entry, low=low, high=high,
                         reference_price=reference_price)


def entry_fill_decision(direction: str, entry, reference_price, candle, *, is_decision_candle: bool):
    """One place for every engine path. Returns (kind, fill_price) or None.

    IMMEDIATE (only while IMMEDIATE_EXECUTION_ENABLED): decision candle, fill at the reference price P.
    TOUCH: the candle range reaches the entry, fill at the entry.
    GAP_OPEN: the candle opens already beyond the entry (price jumped over it), fill at the open."""
    from .activation_contract import gap_fill_price
    d = str(direction or "").upper()
    if entry is None or d not in {"LONG", "SHORT"}:
        return None
    if is_decision_candle and entry_is_immediate(d, entry, reference_price):
        return ("IMMEDIATE", reference_price)
    if not entry_reached(d, entry, reference_price, high=candle.high, low=candle.low):
        return None
    gap = gap_fill_price(d, "LIMIT", entry, open_price=candle.open, reference_price=reference_price)
    return gap if gap is not None else ("TOUCH", entry)


@dataclass(frozen=True)
class MarketObservation:
    asset: str
    market: str | None
    as_of: datetime
    price: Decimal
    data_source: str


@dataclass(frozen=True)
class MarketCandle:
    asset: str
    market: str | None
    open_time: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    data_source: str


class _FuturesUnavailable(BaseException):
    """Raised by the detector when the FUTURES series cannot serve a fetch. A BaseException so no broad `except Exception`
    inside a replay can swallow it; replay_g6 is the only place that catches it and it then redoes the WHOLE run on SPOT."""


_SERIES_OVERRIDE: contextvars.ContextVar = contextvars.ContextVar("historical_replay_series_override", default=None)


@contextlib.contextmanager
def series_override(market: str):
    """The existing ContextVar mechanism as a with-block (item 1c: a followed item's CONFIRMED market). Every _fetch_market caller inside it,
    also inside asyncio.to_thread (the thread gets a copy of the context), sees `market`; outside it nothing changes."""
    token = _SERIES_OVERRIDE.set(market)
    try:
        yield
    finally:
        _SERIES_OVERRIDE.reset(token)


class _FuturesDetectorProvider:
    """Wraps a provider for the FUTURES attempt of a signal with no market: any FUTURES fetch that errors or returns no
    candles aborts the attempt, so one run never mixes two series. Only the methods the wrapped provider has are
    exposed (the replay branches on hasattr)."""

    _METHODS = ("fetch", "fetch_with_coverage", "fetch_daily", "fetch_minute_day")

    def __init__(self, provider):
        # Per-attempt counter (this object lives for one FUTURES attempt only): only the FIRST (primary) fetch can mean
        # "FUTURES has no data for this symbol/time". A later empty window (maintenance gap, delisting, window past the
        # last candle) is legitimate and flows to the normal coverage handling on the same series.
        self._calls = 0
        for name in self._METHODS:
            if hasattr(provider, name):
                setattr(self, name, self._wrap(getattr(provider, name)))
        if hasattr(provider, "client"):
            self.client = provider.client

    def _wrap(self, target):
        def call(*args, **kwargs):
            from capitalguard.infrastructure.market.binance_client import HistoricalMarketProviderError
            primary = self._calls == 0
            self._calls += 1
            try:
                result = target(*args, **kwargs)
            except HistoricalMarketProviderError as exc:
                # ANY provider error on the FUTURES attempt (not only the first fetch) abandons the whole attempt; the run
                # is redone entirely on SPOT, so a series is never mixed and a later-fetch error no longer ends in a failed run.
                raise _FuturesUnavailable(type(exc).__name__) from exc
            first = result[0] if isinstance(result, tuple) and result else result
            if primary and isinstance(first, (list, tuple)) and not first:
                raise _FuturesUnavailable("no_candles")
            return result

        return call


_KNOWN_QUOTES = ("FDUSD", "USDT", "USDC", "BUSD", "TUSD", "USDP", "DAI", "BTC", "ETH", "BNB", "EUR", "TRY", "GBP", "BRL", "JPY", "USD")


class HistoricalMarketReplayService:
    def __init__(
        self,
        signal_service: HistoricalSignalService | None = None,
    ):
        self.signal_service = signal_service or HistoricalSignalService()
        self.intra_candle_resolver = None

    @staticmethod
    def _artifact_payload(*, signal_id: int, asset: str | None, market: str | None, interval: str, candles: list[MarketCandle], replay_end: datetime, provider_endpoint: str | None, replay_version: str = REPLAY_VERSION) -> dict:
        return {
            "signal_id": signal_id,
            "asset": asset,
            "market": market,
            "interval": interval,
            "replay_end": replay_end.isoformat(),
            "provider_endpoint": provider_endpoint,
            "replay_version": replay_version,
            "candles": [
                {
                    "open_time": candle.open_time.isoformat(),
                    "open": str(candle.open),
                    "high": str(candle.high),
                    "low": str(candle.low),
                    "close": str(candle.close),
                    "volume": str(candle.volume),
                    "data_source": candle.data_source,
                }
                for candle in candles
            ],
        }

    @staticmethod
    def _artifact_hash(payload: dict) -> str:
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    @staticmethod
    def _request_fingerprint(*, signal_id: int, materialization_id: int, start: datetime, replay_end: datetime, interval: str, limit: int, retry_of_fingerprint: str | None = None, market_series: str | None = None) -> str:
        payload = {
            "signal_id": signal_id,
            "materialization_id": materialization_id,
            "start": start.isoformat(),
            "replay_end": replay_end.isoformat(),
            "interval": interval,
            "limit": limit,
            "retry_of_fingerprint": retry_of_fingerprint,
            "replay_version": REPLAY_VERSION,
            "policy_version": REPLAY_POLICY_VERSION,
        }
        if market_series:
            # Only a non-default series enters the fingerprint, so every existing (spot) run keeps its fingerprint while a
            # futures series, or a switch flip, can never return a run fetched from another series.
            payload["market_series"] = market_series
        return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()

    def _record_market_evidence(
        self,
        session: Session,
        *,
        signal_id: int,
        asset: str | None,
        market: str | None,
        interval: str,
        candles: list[MarketCandle],
        replay_end: datetime,
        provider_endpoint: str | None = None,
        replay_run_id: int | None = None,
        fetched_at: datetime | None = None,
        data_as_of_status: str = "UNVERIFIABLE",
        ambiguity_status: str = "NONE",
        quality_status: str = "UNASSESSED",
    ) -> HistoricalMarketEvidence | None:
        if not candles:
            return None
        payload = self._artifact_payload(
            signal_id=signal_id,
            asset=asset,
            market=market,
            interval=interval,
            candles=candles,
            replay_end=replay_end,
            provider_endpoint=provider_endpoint,
        )
        artifact_hash = self._artifact_hash(payload)
        range_start = min(self._utc(candle.open_time) for candle in candles)
        range_end = max(self._utc(candle.open_time) for candle in candles)
        providers = sorted({candle.data_source for candle in candles if candle.data_source})
        provider = providers[0] if len(providers) == 1 else "MULTI_SOURCE"
        artifact_key = f"signal:{signal_id}:interval:{interval}:start:{range_start.isoformat()}:end:{range_end.isoformat()}:hash:{artifact_hash}"
        replay_run_ref = None
        if replay_run_id is not None:
            run = session.get(HistoricalReplayRun, replay_run_id)
            if run is None:
                raise HistoricalSignalValidationError("ReplayRun does not exist")
            replay_run_ref = f"HMKT-{uuid4().hex[:24].upper()}"
        existing = session.execute(select(HistoricalMarketEvidence).where(HistoricalMarketEvidence.artifact_key == artifact_key)).scalar_one_or_none()
        if existing is not None:
            if replay_run_id is not None and existing.replay_run_id is None:
                existing.replay_run_id = replay_run_id
            existing_metadata = dict(existing.metadata_json or {})
            existing_metadata.update({
                "replay_version": REPLAY_VERSION,
                "data_as_of_status": existing_metadata.get("data_as_of_status", data_as_of_status),
                "fetched_at": existing_metadata.get("fetched_at", fetched_at.isoformat() if fetched_at else None),
                "ambiguity_status": ambiguity_status,
                "quality_status": quality_status,
            })
            existing.metadata_json = existing_metadata
            session.flush()
            return existing
        evidence = HistoricalMarketEvidence(
            signal_id=signal_id,
            replay_run_id=replay_run_id,
            replay_run_ref=replay_run_ref or f"HMKT-{uuid4().hex[:24].upper()}",
            provider=provider,
            provider_endpoint=provider_endpoint,
            asset=str(asset or "").upper(),
            market=market,
            interval=interval,
            range_start=range_start,
            range_end=range_end,
            candle_count=len(candles),
            artifact_hash=artifact_hash,
            artifact_key=artifact_key,
            metadata_json={
                **payload,
                "replay_version": REPLAY_VERSION,
                "fetched_at": fetched_at.isoformat() if fetched_at else None,
                "data_as_of_status": data_as_of_status,
                "ambiguity_status": ambiguity_status,
                "quality_status": quality_status,
            },
        )
        try:
            with session.begin_nested():
                session.add(evidence)
                session.flush()
        except IntegrityError:
            existing = session.execute(select(HistoricalMarketEvidence).where(HistoricalMarketEvidence.artifact_key == artifact_key)).scalar_one_or_none()
            if existing is None:
                raise
            if replay_run_id is not None and existing.replay_run_id is None:
                existing.replay_run_id = replay_run_id
                session.flush()
            return existing
        return evidence

    @staticmethod
    def candle_is_closed(open_time: datetime, step: timedelta, as_of: datetime) -> bool:
        """A candle is usable only once its entire OHLC interval has ended."""
        return open_time + step <= as_of

    @staticmethod
    def _utc(value: datetime) -> datetime:
        """Return a timezone-aware UTC datetime.

        SQLite does not preserve timezone information for DateTime(timezone=True)
        columns; values written as UTC come back naive. Every write path in this
        service stores UTC timestamps, so a naive value loaded from SQLite is
        interpreted as UTC. PostgreSQL returns timezone-aware values and is
        unaffected. The conversion is a persistence boundary normalization; it
        does not reinterpret the semantic meaning of the timestamp.
        """
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)

    @staticmethod
    def _decimal(value) -> Decimal | None:
        if value is None:
            return None
        try:
            result = Decimal(str(value))
            return result if result.is_finite() else None
        except Exception:
            return None

    @staticmethod
    def _hit(side: str | None, price: Decimal, level: Decimal) -> bool:
        return price >= level if str(side or "").upper() == "LONG" else price <= level

    @staticmethod
    def _stop_hit(side: str | None, price: Decimal, stop: Decimal) -> bool:
        return price <= stop if str(side or "").upper() == "LONG" else price >= stop

    @staticmethod
    def _range_target_hit(side: str | None, high: Decimal, low: Decimal, level: Decimal) -> bool:
        return high >= level if str(side or "").upper() == "LONG" else low <= level

    @staticmethod
    def _range_stop_hit(side: str | None, high: Decimal, low: Decimal, stop: Decimal) -> bool:
        return low <= stop if str(side or "").upper() == "LONG" else high >= stop

    @staticmethod
    def _candle_target_hit(side: str | None, candle: MarketCandle, level: Decimal) -> bool:
        return HistoricalMarketReplayService._range_target_hit(side, candle.high, candle.low, level)

    @staticmethod
    def _candle_stop_hit(side: str | None, candle: MarketCandle, stop: Decimal) -> bool:
        return HistoricalMarketReplayService._range_stop_hit(side, candle.high, candle.low, stop)

    @staticmethod
    def _gap_exit(side: str | None, candle_open, level: Decimal, *, is_stop: bool) -> tuple[Decimal, str]:
        """CG-A04 unified gap rule (main engine = zones engine): a candle that OPENS beyond the
        exit level exits at that open, never at the better level price; a touch inside the candle
        exits at the level. Returns (exit_price, rule) with rule GAP_OPEN or LEVEL."""
        opening = HistoricalMarketReplayService._decimal(candle_open)
        if opening is None or level is None:
            return level, "LEVEL"
        long_side = str(side or "").upper() == "LONG"
        beyond = (opening < level if long_side else opening > level) if is_stop else (opening > level if long_side else opening < level)
        return (opening, "GAP_OPEN") if beyond else (level, "LEVEL")

    @staticmethod
    def _relative_target_basis(signal) -> dict | None:
        rows = signal.targets if isinstance(signal.targets, list) else []
        markers = [row.get("relative_basis") for row in rows if isinstance(row, dict) and "relative_basis" in row]
        if not markers:
            return None
        if len(rows) != 1 or len(markers) != 1 or not isinstance(markers[0], dict):
            raise HistoricalSignalValidationError("Relative target basis is incomplete")
        return markers[0]

    def _signal_levels(self, session: Session, signal_id: int):
        signal = session.get(HistoricalSignal, signal_id)
        if signal is None:
            raise HistoricalSignalValidationError("Historical signal does not exist")
        entry = self._decimal(signal.entry)
        stop = self._decimal(signal.stop_loss)
        targets = signal.targets if isinstance(signal.targets, list) else []
        target_levels = []
        seen_prices = set()
        for target in targets:
            if not isinstance(target, dict): continue
            level = self._decimal(target.get("price"))
            if level is None or level in seen_prices: continue
            seen_prices.add(level); target_levels.append(level)
        _side = str(signal.side or "").upper()
        if entry is not None and target_levels:
            if _side == "LONG" and any(level <= entry for level in target_levels):
                raise HistoricalSignalValidationError(
                    "SANITY_TARGET_WRONG_SIDE: a LONG target at or below the entry is never simulated (owner #171 rule)",
                    reason=HistoricalValidationReason.TARGET_WRONG_SIDE,
                )
            if _side == "SHORT" and any(level >= entry for level in target_levels):
                raise HistoricalSignalValidationError(
                    "SANITY_TARGET_WRONG_SIDE: a SHORT target at or above the entry is never simulated (owner #171 rule)",
                    reason=HistoricalValidationReason.TARGET_WRONG_SIDE,
                )
        return signal, entry, stop, target_levels

    @staticmethod
    def _parse_close_tf(value) -> timedelta | None:
        # The ONE Core normalizer: H1/H4/D1 and 1h/4h/1d are the same frame.
        from capitalguard.application.services.stop_close_evidence import stop_close_seconds
        seconds = stop_close_seconds(value)
        return timedelta(seconds=seconds) if seconds else None

    def _stop_close_tf(self, session: Session, signal_id: int, materialization_id: int | None = None) -> timedelta | None:
        """Timeframe whose CLOSE triggers the stop, only when the post stated it (stored by the materializer).
        None = the stop is a plain price touched at any moment, like an exchange stop."""
        try:
            query = select(HistoricalSignalMaterialization.provenance_json).where(HistoricalSignalMaterialization.signal_id == signal_id)
            if materialization_id is not None:
                query = query.where(HistoricalSignalMaterialization.id == materialization_id)
            rows = session.execute(query.order_by(HistoricalSignalMaterialization.id.desc())).scalars().all()
        except Exception:
            return None
        for provenance in rows[:1]:   # the requested (or latest) materialization decides, never an older one
            value = str((provenance or {}).get("stop_close") or "").lower() if isinstance(provenance, dict) else ""
            tf = self._parse_close_tf(value)
            if tf is not None:
                return tf
        return None

    def _entry_levels(self, session: Session, signal_id: int, entry) -> list:
        """Stated entry levels [(price, weight_pct|None)] (N, no limit) from the latest
        materialization provenance. Weights may be unknown: the path still runs per
        level and money stays unresolved downstream. [] when unstated/malformed."""
        try:
            rows = session.execute(
                select(HistoricalSignalMaterialization.provenance_json)
                .where(HistoricalSignalMaterialization.signal_id == signal_id)
                .order_by(HistoricalSignalMaterialization.id.desc())).scalars().all()
        except Exception:
            return []
        raw = (rows[0] or {}).get("entry_levels") if rows and isinstance(rows[0], dict) else None
        if not isinstance(raw, list) or len(raw) < 2:
            return []
        levels = []
        for row in raw:
            if not isinstance(row, dict):
                return []
            price = self._decimal(row.get("price"))
            weight = self._decimal(row.get("weight_pct")) if row.get("weight_pct") is not None else None
            if price is None or price <= 0 or (weight is not None and not weight.is_finite()):
                return []
            # An out-of-range stated weight still runs the price path per
            # level; measurement classifies it and blocks official money.
            levels.append((price, weight))
        if levels[0][0] != entry or len({pr for pr, _w in levels}) != len(levels):
            return []
        return levels

    def _entry_weights_conflicting(self, session: Session, signal_id: int) -> bool:
        """The structured-review weight-conflict flag saved by G5, if any."""
        try:
            rows = session.execute(
                select(HistoricalSignalMaterialization.provenance_json)
                .where(HistoricalSignalMaterialization.signal_id == signal_id)
                .order_by(HistoricalSignalMaterialization.id.desc())).scalars().all()
        except Exception:
            return False
        return bool(rows and isinstance(rows[0], dict) and rows[0].get("entry_weights_conflicting"))

    @staticmethod
    def _levels_event_data(levels: list, weights_conflicting: bool = False) -> dict:
        """Event-carried levels + conflict flag: measurement reads both from
        the activation events, so official PnL/R blocks while the price
        activations themselves stay recorded."""
        if not levels:
            return {}
        out = {"entry_levels": [{"price": str(pr), "weight_pct": str(w) if w is not None else None}
                                for pr, w in levels]}
        if weights_conflicting:
            out["entry_weights_conflicting"] = True
        return out

    @staticmethod
    def _close_stop_hit(side: str | None, candle: MarketCandle, stop: Decimal, *, closes_at: datetime, tf: timedelta, step: timedelta) -> bool:
        """The stop fires only on the candle that CLOSES a tf boundary (UTC) with its close beyond the stop."""
        # A candle longer than tf still closes on a tf boundary (a 1d candle closes on every 4h boundary); the series is then
        # coarser than the stated timeframe and the event records that, instead of the stop silently never firing.
        if int(closes_at.timestamp()) % int(tf.total_seconds()) != 0:
            return False
        return candle.close <= stop if str(side or "").upper() == "LONG" else candle.close >= stop

    def _g5_materialization(self, session: Session, *, signal_id: int, materialization_id: int) -> HistoricalSignalMaterialization:
        materialization = session.get(HistoricalSignalMaterialization, materialization_id)
        if materialization is None or materialization.signal_id != signal_id:
            raise HistoricalSignalValidationError("G6 requires a matching G5 materialization")
        return materialization

    @staticmethod
    def _source_lifecycle(session: Session, *, signal_id: int) -> list[dict]:
        rows = session.execute(
            select(HistoricalSignalMaterialization, HistoricalRecommendationDraft)
            .join(HistoricalRecommendationDraft, HistoricalRecommendationDraft.id == HistoricalSignalMaterialization.draft_id)
            .where(HistoricalSignalMaterialization.signal_id == signal_id)
            .order_by(HistoricalSignalMaterialization.source_timestamp, HistoricalSignalMaterialization.id)
        ).all()
        return [
            {
                "materialization_id": materialization.id,
                "draft_id": draft.id,
                "materialization_kind": materialization.materialization_kind,
                "draft_kind": draft.draft_kind,
                "revision_id": materialization.revision_id,
                "source_timestamp": materialization.source_timestamp.isoformat(),
                "related_materialization_id": materialization.related_materialization_id,
            }
            for materialization, draft in rows
        ]

    def _get_or_create_run(
        self,
        session: Session,
        *,
        signal_id: int,
        materialization_id: int,
        start: datetime,
        replay_end: datetime,
        interval: str,
        limit: int,
        retry_of_fingerprint: str | None = None,
        reprocess_of_run_id: int | None = None,
    ) -> tuple[HistoricalReplayRun, bool]:
        series = str(self._fetch_market(self._signal_levels(session, signal_id)[0]) or "SPOT").upper()
        fingerprint = self._request_fingerprint(
            market_series="FUTURES" if series.startswith("FUTURES") else None,
            signal_id=signal_id,
            materialization_id=materialization_id,
            start=start,
            replay_end=replay_end,
            interval=interval,
            limit=limit,
            retry_of_fingerprint=retry_of_fingerprint,
        )
        existing = session.execute(select(HistoricalReplayRun).where(HistoricalReplayRun.request_fingerprint == fingerprint)).scalar_one_or_none()
        if existing is not None:
            return existing, False
        run = HistoricalReplayRun(
            run_ref=f"HREP-{uuid4().hex[:24].upper()}",
            signal_id=signal_id,
            materialization_id=materialization_id,
            request_fingerprint=fingerprint,
            replay_version=REPLAY_VERSION,
            policy_version=REPLAY_POLICY_VERSION,
            reprocess_of_run_id=reprocess_of_run_id,
            status="RUNNING",
            window_start=start,
            window_end=replay_end,
            interval=interval,
            limit_count=limit,
        )
        try:
            with session.begin_nested():
                session.add(run)
                session.flush()
        except IntegrityError:
            existing = session.execute(select(HistoricalReplayRun).where(HistoricalReplayRun.request_fingerprint == fingerprint)).scalar_one_or_none()
            if existing is None:
                raise
            return existing, False
        return run, True

    @staticmethod
    def _coverage_from_candles(*, start: datetime, end: datetime, interval: str, candles: list[MarketCandle]) -> HistoricalCoverage:
        return calculate_historical_coverage(
            requested_start=start,
            requested_end=end,
            candle_times=(candle.open_time for candle in candles),
            interval=interval_delta(interval),
        )

    def retry_g6(self, session: Session, *, receipt_id: int, provider=None) -> dict:
        """Re-evaluate a persisted replay through the single Decision Authority.

        This method deliberately has no status-only retry gate. A duplicate receipt
        may therefore resolve to REUSE, or create a new non-destructive ReplayRun.
        """
        import logging

        receipt = session.get(HistoricalForwardReceipt, receipt_id)
        if receipt is None or receipt.evidence_id is None:
            raise HistoricalSignalValidationError("Historical receipt does not have replayable evidence")
        evidence = session.get(HistoricalSignalEvidence, receipt.evidence_id)
        if evidence is None or not evidence.signals:
            raise HistoricalSignalValidationError("Historical receipt does not have a materialized signal")
        signal = sorted(evidence.signals, key=lambda item: item.id)[0]
        materialization = session.execute(
            select(HistoricalSignalMaterialization)
            .where(HistoricalSignalMaterialization.signal_id == signal.id)
            .order_by(HistoricalSignalMaterialization.id.desc())
        ).scalars().first()
        if materialization is None:
            raise HistoricalSignalValidationError("Historical signal has no G5 materialization")
        previous = session.execute(
            select(HistoricalReplayRun)
            .where(
                HistoricalReplayRun.signal_id == signal.id,
                HistoricalReplayRun.materialization_id == materialization.id,
            )
            .order_by(HistoricalReplayRun.started_at.desc(), HistoricalReplayRun.id.desc())
        ).scalars().first()

        authority = HistoricalReplayDecisionAuthority()
        decision = authority.decide(previous)

        # ✅ CONSCIOUS IMPLEMENTATION (D1): the audit record is emitted through
        # the ReplayDecision contract itself — no dict duplication, single source of truth.
        # The contract guarantees unavailable values are NULL, not fabricated.
        def emit_decision_audit(run=None) -> dict:
            audit = decision.audit_record(
                batch_id=getattr(receipt, "batch_id", None),
                receipt_id=receipt.id,
                signal_id=signal.id,
                materialization_id=materialization.id,
                new_run_id=getattr(run, "id", None),
                new_fingerprint=(
                    getattr(run, "request_fingerprint", None)
                    if decision.is_reprocess
                    else (getattr(previous, "request_fingerprint", None) if previous is not None else None)
                ),
                lineage_parent=getattr(previous, "id", None),
            )
            logging.getLogger(__name__).info(
                "G6_REPLAY_AUDIT %s",
                json.dumps(audit, sort_keys=True, default=str),
            )
            return audit

        logging.getLogger(__name__).info(
            "G6 replay decision action=%s reason=%s previous_run=%s previous_status=%s previous_version=%s current_version=%s previous_policy=%s current_policy=%s coverage=%s",
            decision.action.value, decision.reason.value, decision.previous_run_id,
            decision.previous_status, decision.previous_replay_version,
            decision.current_replay_version, decision.previous_policy_version,
            decision.current_policy_version, decision.coverage.reason,
        )

        if not decision.is_reprocess and previous is not None:
            audit = emit_decision_audit(previous)
            return {
                "run": previous,
                "events": list(previous.events or []),
                "status": previous.status,
                "replayed": True,
                "retry_skipped": True,
                "decision": decision,
                "audit_record": audit,
            }

        if previous is None:
            start = self._utc(signal.decision_timestamp)
            replay_end = datetime.now(timezone.utc)
            retry_of_fingerprint = None
            reprocess_of_run_id = None
            interval = "1m"
            limit = 1500
        else:
            # SQLite does not preserve timezone information on DateTime(timezone=True)
            # columns; normalize persisted naive timestamps to UTC before replay.
            # PostgreSQL returns timezone-aware values and is unaffected.
            start = previous.window_start
            if start is not None and start.tzinfo is None:
                start = start.replace(tzinfo=timezone.utc)
            replay_end = previous.window_end
            if replay_end is not None and replay_end.tzinfo is None:
                replay_end = replay_end.replace(tzinfo=timezone.utc)
            if previous.status in ("REPLAY_PARTIAL", "FAILED"):
                # A partial/failed run measured only the window that existed when it ran
                # (a re-forward minutes after publication left a window of seconds).
                # Refreshing it must look at the market up to now, not the old end.
                now_utc = datetime.now(timezone.utc)
                if replay_end is None or now_utc > replay_end:
                    replay_end = now_utc
            retry_of_fingerprint = previous.request_fingerprint
            reprocess_of_run_id = previous.id
            interval = previous.interval
            limit = previous.limit_count

        result = self.replay_g6(
            session,
            signal_id=signal.id,
            materialization_id=materialization.id,
            start=start,
            replay_end=replay_end,
            interval=interval,
            limit=limit,
            provider=provider,
            retry_of_fingerprint=retry_of_fingerprint,
            reprocess_of_run_id=reprocess_of_run_id,
        )
        result["decision"] = decision
        result["audit_record"] = emit_decision_audit(result.get("run"))
        return result

    def _replay_g6_annual_adaptive(
        self,
        session: Session,
        *,
        signal_id: int,
        materialization_id: int,
        start: datetime,
        replay_end: datetime,
        limit: int,
        provider,
        retry_of_fingerprint: str | None = None,
        reprocess_of_run_id: int | None = None,
    ) -> dict:
        """Traverse daily candles in 365-day chunks and drill down only critical days."""
        signal, entry, stop, target_levels = self._signal_levels(session, signal_id)
        _levels = self._entry_levels(session, signal_id, entry)
        _weights_conflicting = self._entry_weights_conflicting(session, signal_id) if _levels else False
        entry2_level = _levels[1][0] if _levels else None
        _level_price = {n: _levels[n - 1][0] for n in range(2, len(_levels) + 1)}
        def _pending_levels(st):
            filled = set(getattr(st, "filled_entry_legs", ()) or ()) | ({2} if getattr(st, "entry2_filled", False) else set())
            return [n for n in _level_price if n not in filled]
        close_tf = self._stop_close_tf(session, signal_id, materialization_id)
        source_lifecycle = self._source_lifecycle(session, signal_id=signal_id)
        end_utc = self._utc(replay_end)
        planner = AdaptiveHistoricalReplayPlanner()
        source_time = self._utc(signal.decision_timestamp)
        day_zero = planner.day_start(source_time)
        macro_start = day_zero + timedelta(days=1)
        run, created = self._get_or_create_run(
            session, signal_id=signal_id, materialization_id=materialization_id,
            start=source_time, replay_end=end_utc, interval="1m", limit=limit,
            retry_of_fingerprint=retry_of_fingerprint, reprocess_of_run_id=reprocess_of_run_id,
        )
        if not created and run.status in {"COMPLETED", "COMPLETED_UNVERIFIABLE"}:
            events = session.execute(select(HistoricalSignalEvent).where(HistoricalSignalEvent.replay_run_id == run.id).order_by(HistoricalSignalEvent.event_timestamp, HistoricalSignalEvent.id)).scalars().all()
            return {"run": run, "events": events, "status": run.status, "replayed": True}

        state = LifecycleState(
            activated=False,
            hit_target_indices=frozenset(),
            remaining_target_indices=frozenset(range(1, len(target_levels) + 1)),
            current_stop=stop,
            lifecycle_state="PENDING_ORDER",
            last_processed_timestamp=None,
        )
        all_events: list[HistoricalSignalEvent] = []
        drilldown_days: list[str] = []
        macro_chunks: list[dict] = []
        macro_statuses: list[str] = []
        minute_statuses: list[str] = []
        macro_times = []
        first_actual = None
        last_actual = None
        macro_expected = 0
        macro_actual = 0
        minute_expected = 0
        minute_actual = 0
        incomplete_after_activation = False
        fetched_at = datetime.now(timezone.utc)

        stored_start = None
        stored_end = None

        def _track_actual(coverage) -> None:
            # The one writer of the run's STORED actual_start/actual_end: daily AND minute coverage both feed it (min start,
            # max end). first_actual/last_actual stay daily-only on purpose: the exit logic below reads them as before.
            nonlocal stored_start, stored_end
            if coverage.actual_start is not None and (stored_start is None or coverage.actual_start < stored_start):
                stored_start = coverage.actual_start
            if coverage.actual_end is not None and (stored_end is None or coverage.actual_end > stored_end):
                stored_end = coverage.actual_end

        def range_touches(candle, level: Decimal, *, is_stop: bool = False) -> bool:
            # The shared touch rule (ج): one implementation for candle and high/low shapes.
            if is_stop:
                return self._candle_stop_hit(signal.side, candle, level)
            return self._candle_target_hit(signal.side, candle, level)

        def daily_stop_touch(candle, level: Decimal) -> bool:
            # A stop that works on the DAILY close is touched by a daily candle only when that candle closes beyond it.
            if close_tf is not None and close_tf >= timedelta(days=1):
                return candle.close <= level if str(signal.side or "").upper() == "LONG" else candle.close >= level
            return range_touches(candle, level, is_stop=True)

        def entry_reaches(candle) -> bool:
            # A pending entry is reached from the decision-price side: LONG low <= entry, SHORT high >= entry.
            return entry_reached(str(signal.side or ""), entry, state.reference_price, high=candle.high, low=candle.low)

        def missing_pre_entry_close_boundary(minutes, window):
            """First sub-daily close boundary at/before the entry fill (or the
            window end when nothing fills) whose closing minute candle is
            absent from the returned minutes, else None.

            Checked BEFORE replay records anything: with partial minutes, a
            missing H4 boundary close before a same-day entry proves neither
            invalidation nor survival through a close-conditioned stop the
            daily candle already touched, so no activation/target after that
            boundary may be recorded. A proven boundary close beyond the
            stop earlier than any missing boundary ends the scan: replay
            itself then records the proven pre-entry invalidation."""
            ordered = sorted(minutes, key=lambda c: self._utc(c.open_time))
            activation_ts = next(
                (self._utc(c.open_time) for c in ordered
                 if entry_fill_decision(signal.side, entry, state.reference_price,
                                        c, is_decision_candle=False) is not None),
                None,
            )
            horizon = activation_ts if activation_ts is not None else window.end
            present_closes = {self._utc(c.open_time) + timedelta(minutes=1): c for c in ordered}
            tf_seconds = int(close_tf.total_seconds())
            boundary = window.start + timedelta(
                seconds=(-int(window.start.timestamp())) % tf_seconds or tf_seconds)
            while boundary <= horizon:
                closing = present_closes.get(boundary)
                if closing is None:
                    return boundary
                if self._close_stop_hit(signal.side, closing, state.current_stop,
                                        closes_at=boundary, tf=close_tf,
                                        step=timedelta(minutes=1)):
                    return None
                boundary += close_tf
            return None

        # Day-0 is resolved causally from the exact signal source timestamp.
        # Daily macro traversal begins on the following UTC day.
        _mcandles: list = []   # minute candles actually replayed, for the card's MFE/MAE
        day_zero_window = planner.minute_window_for_day(
            day=day_zero, signal_source_time=source_time, now=end_utc
        )
        day_zero_incomplete = False
        self._stop_before_entry = False
        self._entry_expired = False
        if day_zero_window is not None:
            minute_fetch = getattr(provider, "fetch_minute_day", None)
            if minute_fetch is None:
                raise HistoricalSignalValidationError("Adaptive G6 provider lacks critical-day minute adapter")
            minutes, minute_endpoint, minute_coverage = minute_fetch(
                asset=self._provider_symbol(signal), market=self._fetch_market(signal),
                start=day_zero_window.start, end=day_zero_window.end,
            )
            minute_statuses.append(minute_coverage.status.value)
            minute_expected += minute_coverage.expected_candles
            minute_actual += minute_coverage.actual_candles
            _track_actual(minute_coverage)
            # The post day is the only day the entry may be reached causally from the post time. If its minute data
            # is missing or starts late or has gaps, later days must not decide the entry (they put the fill at the
            # next day's open at a price the trade never had). Stop and say so.
            _first_min = min((self._utc(c.open_time) for c in minutes), default=None)
            day_zero_incomplete = bool(minutes) and (
                _first_min > self._utc(day_zero_window.start) + timedelta(minutes=5)
                or minute_coverage.status.value == "GAPPED"
            )
            if minutes:
                drilldown_days.append(day_zero.isoformat())
                _mcandles.extend(minutes)
                day_events = self.replay_candles(
                    session, signal_id=signal_id, candles=minutes, replay_end=day_zero_window.end,
                    interval="1m", provider_endpoint=minute_endpoint, replay_run_id=run.id,
                    fetched_at=fetched_at, data_as_of_status="UNVERIFIABLE", refresh_ranking=False,
                    resolver_client=getattr(provider, "client", None), initial_state=state, stop_close_tf=close_tf,
                )
                all_events.extend(day_events)
                hit = set(state.hit_target_indices)
                activated = state.activated
                entry2_filled = state.entry2_filled
                filled_legs = set(getattr(state, "filled_entry_legs", ()) or ()) | ({2} if entry2_filled else set())
                lifecycle = state.lifecycle_state
                last_ts = state.last_processed_timestamp
                for event in day_events:
                    event_type = str(event.event_type)
                    last_ts = event.event_timestamp
                    if event_type == "ACTIVATED":
                        activated = True; lifecycle = "ACTIVE_POSITION"
                    elif event_type.startswith("ENTRY") and event_type[5:].isascii() and event_type[5:].isdigit():
                        activated = True; lifecycle = "ACTIVE_POSITION"; filled_legs.add(int(event_type[5:])); entry2_filled = 2 in filled_legs
                    elif event_type.startswith("TP") and event_type[2:].isascii() and event_type[2:].isdigit():
                        hit.add(int(event_type[2:])); lifecycle = "CLOSED_TARGETS" if len(hit) == len(target_levels) else "ACTIVE_POSITION"
                    elif event_type == "SL":
                        lifecycle = "CLOSED_STOP"
                    elif event_type == "CLOSE":
                        lifecycle = "CLOSED_UNVERIFIABLE"
                    elif event_type == "AMBIGUOUS":
                        lifecycle = "CLOSED_UNVERIFIABLE"
                if getattr(self, "_pre_fill_invalidated", False) and not activated and lifecycle == "PENDING_ORDER":
                    lifecycle = "CLOSED_STOP"; self._stop_before_entry = True  # D-order invalidated by the stop before any fill: later days must not fill it
                state = LifecycleState(
                    activated=activated, hit_target_indices=frozenset(hit),
                    remaining_target_indices=frozenset(set(range(1, len(target_levels) + 1)) - hit),
                    current_stop=state.current_stop, lifecycle_state=lifecycle,
                    last_processed_timestamp=last_ts, reference_price=state.reference_price if state.reference_price is not None else self._first_open_after(minutes, self._utc(signal.decision_timestamp)),
                    entry2_filled=entry2_filled,
                    filled_entry_legs=frozenset(filled_legs),
                )

        day_zero_stop = bool(day_zero_incomplete and not state.activated and not planner.terminal(state))
        # A stop reached before any fill ended the trade on the day it happened: no later day may be fetched or filled.
        for annual in ([] if (day_zero_stop or self._stop_before_entry) else planner.annual_windows(macro_start, end_utc)):
            daily_fetch = getattr(provider, "fetch_daily", None)
            if daily_fetch is None:
                raise HistoricalSignalValidationError("Adaptive G6 provider lacks daily coverage adapter")
            daily, endpoint, coverage = daily_fetch(
                asset=self._provider_symbol(signal), market=self._fetch_market(signal),
                start=annual.start, end=annual.end, limit=annual.limit,
            )
            macro_statuses.append(coverage.status.value)
            macro_times.extend(self._utc(c.open_time) for c in daily)
            macro_expected += coverage.expected_candles
            macro_actual += coverage.actual_candles
            if coverage.actual_start is not None and (first_actual is None or coverage.actual_start < first_actual):
                first_actual = coverage.actual_start
            if coverage.actual_end is not None and (last_actual is None or coverage.actual_end > last_actual):
                last_actual = coverage.actual_end
            _track_actual(coverage)
            macro_chunks.append({
                "start": annual.start.isoformat(), "end": annual.end.isoformat(),
                "limit": annual.limit, "coverage_status": coverage.status.value,
                "coverage_ratio": coverage.coverage_ratio,
                "actual_start": coverage.actual_start.isoformat() if coverage.actual_start else None,
                "actual_end": coverage.actual_end.isoformat() if coverage.actual_end else None,
            })

            for day_candle in sorted(daily, key=lambda item: self._utc(item.open_time)):
                if planner.terminal(state):
                    break  # P0-2: day zero (or an earlier day) already closed the position; no later day may add events
                day = planner.day_start(day_candle.open_time)
                if day < macro_start or day >= end_utc:
                    continue
                is_day_zero = day == macro_start
                if is_day_zero:
                    critical = True
                elif state.activated:
                    critical = bool(
                        state.current_stop is not None and daily_stop_touch(day_candle, state.current_stop)
                    ) or bool(
                        not state.hit_target_indices
                        and any(range_touches(day_candle, _level_price[n], is_stop=True) for n in _pending_levels(state))
                    ) or any(
                        index in state.remaining_target_indices and range_touches(day_candle, level)
                        for index, level in enumerate(target_levels, start=1)
                    )
                else:
                    # A pre-entry stop day is critical too: only the minute
                    # evidence can prove (or clear) a close-conditioned stop
                    # (e.g. an H4 close beyond it) before a later entry day
                    # is allowed to fill. Skipping it would assume the plan
                    # survived a stop it may already have closed through.
                    critical = (entry is not None and entry_reaches(day_candle)) or bool(
                        state.current_stop is not None
                        and daily_stop_touch(day_candle, state.current_stop)
                    )
                if not critical:
                    continue

                window = planner.minute_window_for_day(
                    day=day, signal_source_time=self._utc(signal.decision_timestamp), now=end_utc
                )
                if window is None:
                    continue
                drilldown_days.append(day.isoformat())
                minute_fetch = getattr(provider, "fetch_minute_day", None)
                if minute_fetch is None:
                    raise HistoricalSignalValidationError("Adaptive G6 provider lacks critical-day minute adapter")
                minutes, minute_endpoint, minute_coverage = minute_fetch(
                    asset=self._provider_symbol(signal), market=self._fetch_market(signal),
                    start=window.start, end=window.end,
                )
                minute_statuses.append(minute_coverage.status.value)
                minute_expected += minute_coverage.expected_candles
                minute_actual += minute_coverage.actual_candles
                _track_actual(minute_coverage)
                if state.activated and minute_coverage.status.value in {"PARTIAL_WINDOW", "GAPPED", "UNAVAILABLE"}: incomplete_after_activation=True
                if not minutes:
                    event_time = self._utc(day_candle.open_time)
                    entry_touched = entry is not None and entry_reaches(day_candle)
                    stop_level = state.current_stop
                    stop_touched = stop_level is not None and daily_stop_touch(day_candle, stop_level)
                    target_events = [(i, level) for i, level in enumerate(target_levels, 1) if i in state.remaining_target_indices and range_touches(day_candle, level)]
                    # A stop that works on a close SHORTER than a day cannot be judged from a daily candle: a wick is not a close.
                    close_unresolved = bool(stop_touched and close_tf is not None and close_tf < timedelta(days=1))
                    if not state.activated:
                        if not entry_touched:
                            # Stop reached before any fill, entry untouched
                            # that day, and no minute evidence was fetched.
                            # A sub-daily close condition (H4) is unresolved
                            # by the daily candle alone: never assume the
                            # plan survived it and fill a later day. A touch
                            # stop, or a daily close beyond a daily-close
                            # stop, is proven by the daily candle itself.
                            _ref = state.reference_price
                            _stop_gates = stop_touched and (
                                _ref is None
                                or (str(signal.side or "").upper() == "LONG" and _ref > stop_level)
                                or (str(signal.side or "").upper() == "SHORT" and _ref < stop_level)
                            )
                            if not _stop_gates:
                                continue
                            if not close_unresolved:
                                state = LifecycleState(
                                    activated=False,
                                    hit_target_indices=state.hit_target_indices,
                                    remaining_target_indices=state.remaining_target_indices,
                                    current_stop=state.current_stop,
                                    lifecycle_state="CLOSED_STOP",
                                    last_processed_timestamp=event_time,
                                    reference_price=state.reference_price,
                                    entry2_filled=state.entry2_filled,
                                    filled_entry_legs=state.filled_entry_legs,
                                )
                                self._stop_before_entry = True
                                break
                            possible = ['SL']
                            ambiguous = True
                        else:
                            possible = ['ACTIVATED']
                            ambiguous = bool(stop_touched or target_events)
                    else:
                        possible = (['SL'] if stop_touched else []) + [f'TP{i}' for i, _ in target_events] + ([f'ENTRY{n}' for n in _pending_levels(state) if range_touches(day_candle, _level_price[n], is_stop=True)] if not state.hit_target_indices else [])
                        if not possible:
                            continue
                        ambiguous = len(possible) != 1 or close_unresolved
                    if ambiguous:
                        all_events.append(self.signal_service.record_event(session, signal_id=signal_id, event_type='AMBIGUOUS', event_timestamp=event_time, market_as_of=event_time, data_source=day_candle.data_source, price=None, replay_status='AMBIGUOUS', event_confidence='0.0000', event_data={'replay_end': end_utc.isoformat(), 'candle_rule': 'DAILY_OHLC_NO_MINUTE_EVIDENCE', 'possible_events': possible, 'stop_close_unresolved': close_unresolved, 'entry_touched': entry_touched, 'stop_touched': stop_touched, 'target_events': [f'TP{i}' for i, _ in target_events], 'high': str(day_candle.high), 'low': str(day_candle.low), 'replay_run_id': run.id}, dedup_key=f'g6:{run.id}:AMBIGUOUS:{event_time.isoformat()}', replay_run_id=run.id, refresh_ranking=False))
                        state = AdaptiveHistoricalReplayPlanner.lifecycle_after_event(state, event_type='AMBIGUOUS', timestamp=event_time)
                        break
                    event_type=possible[0]; target_index=int(event_type[2:]) if event_type.startswith('TP') else None
                    _daily_exit = (day_candle.close, "ACTUAL_CLOSE") if event_type=='SL' and close_tf is not None and close_tf >= timedelta(days=1) else self._gap_exit(signal.side, day_candle.open, stop_level, is_stop=True) if event_type=='SL' else self._gap_exit(signal.side, day_candle.open, target_levels[target_index-1], is_stop=False) if event_type.startswith('TP') else (None, None)
                    event_price=entry if event_type=='ACTIVATED' else _level_price.get(int(event_type[5:])) if event_type.startswith('ENTRY') else _daily_exit[0]
                    all_events.append(self.signal_service.record_event(session, signal_id=signal_id, event_type=event_type, event_timestamp=event_time, market_as_of=event_time, data_source=day_candle.data_source, price=event_price, replay_status='INFERRED', event_confidence='0.5000', event_data={'replay_end': end_utc.isoformat(), 'candle_rule': 'DAILY_OHLC_SINGLE_EVENT', 'replay_run_id': run.id, 'candle_step_seconds': 86400, 'coarse_series': True, **self._levels_event_data(_levels, _weights_conflicting), **({'exit_price_rule': _daily_exit[1]} if _daily_exit[1] else {})}, dedup_key=f'g6:{run.id}:{event_type}:{event_time.isoformat()}', replay_run_id=run.id, refresh_ranking=False))
                    state = AdaptiveHistoricalReplayPlanner.lifecycle_after_event(state, event_type=event_type, target_index=target_index, stop=state.current_stop, timestamp=event_time)
                    if planner.terminal(state):
                        break  # P0-2: after SL / the last target the position is closed; later days must not add events
                    continue
                _mcandles.extend(minutes)
                # Pre-entry sub-daily close stop reached today: the tf
                # boundary closes are the evidence. With partial minutes, a
                # missing boundary close before a same-day entry is named
                # unresolved BEFORE replay, so no activation/target after
                # that boundary is recorded on an assumed clear close.
                _pre_entry_close_stop_day = bool(
                    not state.activated and close_tf is not None
                    and close_tf < timedelta(days=1)
                    and state.current_stop is not None
                    and daily_stop_touch(day_candle, state.current_stop)
                    and (state.reference_price is None
                         or (str(signal.side or "").upper() == "LONG" and state.reference_price > state.current_stop)
                         or (str(signal.side or "").upper() == "SHORT" and state.reference_price < state.current_stop))
                )
                if _pre_entry_close_stop_day:
                    _missing_boundary = missing_pre_entry_close_boundary(minutes, window)
                    if _missing_boundary is not None:
                        _event_time = self._utc(day_candle.open_time)
                        all_events.append(self.signal_service.record_event(
                            session, signal_id=signal_id, event_type='AMBIGUOUS',
                            event_timestamp=_event_time, market_as_of=_event_time,
                            data_source=day_candle.data_source, price=None,
                            replay_status='AMBIGUOUS', event_confidence='0.0000',
                            event_data={'replay_end': end_utc.isoformat(), 'candle_rule': 'DAILY_OHLC_NO_MINUTE_EVIDENCE', 'possible_events': ['SL'], 'stop_close_unresolved': True, 'missing_close_boundary': _missing_boundary.isoformat(), 'entry_touched': bool(entry is not None and entry_reaches(day_candle)), 'stop_touched': True, 'target_events': [], 'high': str(day_candle.high), 'low': str(day_candle.low), 'replay_run_id': run.id},
                            dedup_key=f'g6:{run.id}:AMBIGUOUS:{_event_time.isoformat()}',
                            replay_run_id=run.id, refresh_ranking=False))
                        state = LifecycleState(
                            activated=False,
                            hit_target_indices=state.hit_target_indices,
                            remaining_target_indices=state.remaining_target_indices,
                            current_stop=state.current_stop,
                            lifecycle_state="CLOSED_UNVERIFIABLE",
                            last_processed_timestamp=_event_time,
                            reference_price=state.reference_price,
                            entry2_filled=state.entry2_filled,
                            filled_entry_legs=state.filled_entry_legs,
                        )
                        break
                day_events = self.replay_candles(
                    session, signal_id=signal_id, candles=minutes, replay_end=window.end,
                    interval="1m", provider_endpoint=minute_endpoint, replay_run_id=run.id,
                    fetched_at=fetched_at, data_as_of_status="UNVERIFIABLE", refresh_ranking=False,
                    resolver_client=getattr(provider, "client", None), initial_state=state, stop_close_tf=close_tf,
                )
                all_events.extend(day_events)
                hit = set(state.hit_target_indices)
                activated = state.activated
                entry2_filled = state.entry2_filled
                filled_legs = set(getattr(state, "filled_entry_legs", ()) or ()) | ({2} if entry2_filled else set())
                lifecycle = state.lifecycle_state
                last_ts = state.last_processed_timestamp
                for event in day_events:
                    event_type = str(event.event_type)
                    last_ts = event.event_timestamp
                    if event_type == "ACTIVATED":
                        activated = True; lifecycle = "ACTIVE_POSITION"
                    elif event_type.startswith("ENTRY") and event_type[5:].isascii() and event_type[5:].isdigit():
                        activated = True; lifecycle = "ACTIVE_POSITION"; filled_legs.add(int(event_type[5:])); entry2_filled = 2 in filled_legs
                    elif event_type.startswith("TP") and event_type[2:].isascii() and event_type[2:].isdigit():
                        hit.add(int(event_type[2:])); lifecycle = "CLOSED_TARGETS" if len(hit) == len(target_levels) else "ACTIVE_POSITION"
                    elif event_type == "SL":
                        lifecycle = "CLOSED_STOP"
                    elif event_type == "CLOSE":
                        lifecycle = "CLOSED_UNVERIFIABLE"
                    elif event_type == "AMBIGUOUS":
                        lifecycle = "CLOSED_UNVERIFIABLE"
                if getattr(self, "_pre_fill_invalidated", False) and not activated and lifecycle == "PENDING_ORDER":
                    lifecycle = "CLOSED_STOP"; self._stop_before_entry = True  # D-order invalidated by the stop before any fill: later days must not fill it
                state = LifecycleState(
                    activated=activated, hit_target_indices=frozenset(hit),
                    remaining_target_indices=frozenset(set(range(1, len(target_levels) + 1)) - hit),
                    current_stop=state.current_stop, lifecycle_state=lifecycle,
                    last_processed_timestamp=last_ts, reference_price=state.reference_price if state.reference_price is not None else self._first_open_after(minutes, self._utc(signal.decision_timestamp)),
                    entry2_filled=entry2_filled,
                    filled_entry_legs=frozenset(filled_legs),
                )
                if planner.terminal(state):
                    break
            if planner.terminal(state):
                break

        terminal_states = {"CLOSED_TARGETS", "CLOSED_STOP", "CLOSED_UNVERIFIABLE"}
        terminal_event = next((event for event in reversed(all_events) if str(event.event_type) in {"SL", "AMBIGUOUS"} or str(event.event_type).startswith("TP")), None)
        if state.lifecycle_state == "CLOSED_UNVERIFIABLE":
            run.status = "COMPLETED_UNVERIFIABLE"; run.termination_reason = "LIFECYCLE_UNVERIFIABLE"; run.exit_timestamp = getattr(terminal_event, "event_timestamp", None)
        elif day_zero_stop:
            run.status = "REPLAY_PARTIAL"; run.termination_reason = "DAY_ZERO_DATA_INCOMPLETE"; run.exit_timestamp = None
        elif incomplete_after_activation:
            run.status = "REPLAY_PARTIAL"; run.termination_reason = "DATA_TRUNCATED_WHILE_ACTIVE"; run.exit_timestamp = last_actual
        elif state.lifecycle_state in terminal_states:
            run.status = "COMPLETED"; run.termination_reason = "STOP_BEFORE_ENTRY" if getattr(self, "_stop_before_entry", False) else "LIFECYCLE_COMPLETED"; run.exit_timestamp = getattr(terminal_event, "event_timestamp", None)
        elif state.activated:
            run.status = "COMPLETED"; run.termination_reason = "HORIZON_REACHED_ACTIVE"; run.exit_timestamp = end_utc
        else:
            run.status = "COMPLETED"; run.termination_reason = "HORIZON_REACHED_UNTRIGGERED"; run.exit_timestamp = end_utc

        coverage_statuses = macro_statuses + (minute_statuses if (state.activated or self._stop_before_entry) else [])
        run.coverage_status = "FULL" if coverage_statuses and not any(status in {"PARTIAL_WINDOW", "GAPPED", "UNAVAILABLE"} for status in coverage_statuses) else ("GAPPED" if "GAPPED" in coverage_statuses else "PARTIAL_WINDOW")
        run.coverage_ratio = (macro_actual / macro_expected) if macro_expected else ((minute_actual / minute_expected) if minute_expected else 0.0)
        run.actual_start = stored_start
        run.actual_end = stored_end
        run.provider = "MULTI_SOURCE"
        run.provider_endpoint = "ADAPTIVE_DAILY_1M"
        run.data_source = run.provider
        run.fetched_at = fetched_at
        run.data_as_of_status = "UNVERIFIABLE"
        run.ambiguity_status = "AMBIGUOUS" if any(str(e.event_type) == "AMBIGUOUS" for e in all_events) else "NONE"
        run.quality_status = "UNVERIFIABLE" if run.ambiguity_status == "AMBIGUOUS" else "UNASSESSED"
        run.provider_metadata = {
            "resolution_mode": "HYBRID_MACRO_DRILLDOWN", "macro_interval": "1d",
            "macro_chunk_days": 365, "critical_days_count": len(drilldown_days),
            "critical_days": drilldown_days, "macro_chunks": macro_chunks,
            "current_stop": str(state.current_stop) if state.current_stop is not None else None,
            "remaining_target_indices": sorted(state.remaining_target_indices),
            "last_processed_timestamp": state.last_processed_timestamp.isoformat() if state.last_processed_timestamp else None,
            "requested_start": source_time.isoformat(), "requested_end": end_utc.isoformat(),
        }
        evidences = session.execute(select(HistoricalMarketEvidence).where(HistoricalMarketEvidence.replay_run_id == run.id)).scalars().all()
        for evidence in evidences:
            metadata = dict(evidence.metadata_json or {})
            metadata.update({
                "resolution_mode": "HYBRID_MACRO_DRILLDOWN",
                "macro_chunk_days": 365,
                "critical_days_count": len(drilldown_days),
            })
            evidence.metadata_json = metadata
        if evidences:
            run.dataset_hash = self._artifact_hash({"evidence_hashes": sorted(e.artifact_hash for e in evidences)})
        run.result_json = {
            "event_ids": [event.id for event in all_events], "event_count": len(all_events),
            "events": [{"id": event.id, "type": event.event_type, "timestamp": event.event_timestamp.isoformat(), "price": str(event.price) if event.price is not None else None, "replay_status": event.replay_status, "confidence": str(event.event_confidence), "data": event.event_data} for event in all_events],
            "ambiguity_status": run.ambiguity_status, "lifecycle_status": state.lifecycle_state, "pnl_percentage": "0" if state.lifecycle_state == "PENDING_ORDER" else None,
            "termination_reason": run.termination_reason, "entry_expired": bool(getattr(self, "_entry_expired", False)),
            "exit_timestamp": run.exit_timestamp.isoformat() if run.exit_timestamp else None,
            "evidence_metadata": {"resolution_mode": "HYBRID_MACRO_DRILLDOWN", "macro_chunk_days": 365, "critical_days_count": len(drilldown_days)},
            "source_lifecycle": source_lifecycle,
            "reference_price_status": "KNOWN" if state.reference_price is not None else "UNKNOWN",
            "approximate_coarse_candles": any(str((event.event_data or {}).get("candle_rule", "")).startswith("DAILY_OHLC") for event in all_events),
        }
        run.completed_at = datetime.now(timezone.utc)
        session.flush()
        if macro_start >= end_utc:
            # Same-day signal: the daily macro range (which starts tomorrow 00:00) is empty; no span to measure.
            coverage = None
        else:
            coverage = self._coverage_from_candles(start=macro_start, end=end_utc, interval="1d", candles=[
                MarketCandle(asset=self._provider_symbol(signal), market=signal.market, open_time=t, open=Decimal("1"), high=Decimal("1"), low=Decimal("1"), close=Decimal("1"), volume=Decimal("1"), data_source="ADAPTIVE_MACRO") for t in macro_times
            ])
        # F-02 remainder: persist the same coverage block and activation-risk flags the standard path stores, so
        # HistoricalReplayDecisionAuthority sees gaps/bounds and the right reason for an adaptive run too.
        # The reuse/reprocess decision itself is unchanged (a non-FULL status is already invalid).
        _risk = bool((not state.activated) and run.coverage_status != "FULL")
        run.result_json = {
            **(run.result_json or {}),
            "activation_risk": _risk,
            "entry_ambiguity": _risk,
            "coverage": None if coverage is None else {
                "status": coverage.status.value, "ratio": coverage.coverage_ratio,
                "requested_start": macro_start.isoformat(), "requested_end": end_utc.isoformat(),
                "actual_start": coverage.actual_start.isoformat() if coverage.actual_start else None,
                "actual_end": coverage.actual_end.isoformat() if coverage.actual_end else None,
                "expected_candles": coverage.expected_candles, "actual_candles": coverage.actual_candles,
                "gaps": [[g0.isoformat(), g1.isoformat()] for g0, g1 in coverage.gaps],
            },
        }
        session.flush()
        return {"run": run, "events": all_events, "status": run.status, "replayed": not created, "coverage": coverage, "measurement_candles": _mcandles}

    @staticmethod
    def _assumed_market_policy() -> str | None:
        """Price series used when a signal has no market of its own; None when the switch is off. Read from config on
        every call (no instance state), so every replay entry point behaves the same and threads cannot leak into each other."""
        from capitalguard.config import settings
        if not getattr(settings, "HISTORICAL_ASSUMED_MARKET_REPLAY_ENABLED", False):
            return None
        value = str(getattr(settings, "HISTORICAL_ASSUMED_MARKET", "") or "").strip().upper()
        return value if value in {"FUTURES", "SPOT"} else None

    @staticmethod
    def _provider_symbol(signal) -> str:
        """Trading symbol for the market-data provider: base asset -> BASE+USDT; quote already present is kept."""
        raw = str(getattr(signal, "asset", "") or "").upper()
        raw = "".join(ch for ch in raw if ch.isalnum())
        if not raw:
            return ""
        # A pair already carries its quote (ETHBTC, BNBETH, EURUSDT): keep it. A bare base (SOL, BTC) gets USDT.
        # The base must be at least 3 letters, so WBTC / STETH / a lone BTC are treated as bare bases.
        for quote in _KNOWN_QUOTES:
            if raw.endswith(quote) and len(raw) - len(quote) >= 3:
                return raw
        return raw + "USDT"

    def _fetch_market(self, signal):
        """Market used only to choose the price series: the signal's own, else the policy assumption. Never stored."""
        return signal.market or _SERIES_OVERRIDE.get() or self._assumed_market_policy()

    def replay_g6(
        self,
        session: Session,
        *,
        signal_id: int,
        materialization_id: int,
        start: datetime,
        replay_end: datetime,
        interval: str = "1m",
        limit: int = 1500,
        provider=None,
        retry_of_fingerprint: str | None = None,
        reprocess_of_run_id: int | None = None,
    ) -> dict:
        """Run G6 from an existing G5 materialization; caller owns commit/rollback."""
        signal = self._signal_levels(session, signal_id)[0]
        kwargs = dict(signal_id=signal_id, materialization_id=materialization_id, start=start, replay_end=replay_end, interval=interval, limit=limit, retry_of_fingerprint=retry_of_fingerprint, reprocess_of_run_id=reprocess_of_run_id)
        fell_back = False
        used = None
        if signal.market:
            result = self._replay_g6_checked(session, provider=provider, **kwargs)
        elif self._assumed_market_policy() == "FUTURES":
            if provider is None:
                from capitalguard.infrastructure.market.historical_ohlcv_provider import BinanceHistoricalOhlcvProvider
                provider = BinanceHistoricalOhlcvProvider()
            # Decide the series ONCE per run: attempt the whole run on FUTURES; if any fetch cannot be served, undo that
            # attempt and redo the whole run on SPOT, so a run never mixes two series.
            token = _SERIES_OVERRIDE.set("FUTURES")
            try:
                with session.begin_nested():
                    result = self._replay_g6_checked(session, provider=_FuturesDetectorProvider(provider), **kwargs)
                used = "FUTURES"
            except _FuturesUnavailable as exc:
                fell_back = True
                logging.getLogger(__name__).warning("FUTURES series unavailable for the whole run (%s); redoing it on SPOT", exc)
            finally:
                _SERIES_OVERRIDE.reset(token)
            if fell_back:
                token = _SERIES_OVERRIDE.set("SPOT")
                try:
                    result = self._replay_g6_checked(session, provider=provider, **kwargs)
                finally:
                    _SERIES_OVERRIDE.reset(token)
                used = "SPOT"
        else:
            result = self._replay_g6_checked(session, provider=provider, **kwargs)
        if isinstance(result, dict):
            run = result.get("run")
            saved = dict(run.result_json or {}) if run is not None else {}
            if result.get("replayed") and ("assumed_market" in saved or "market_fallback" in saved):
                # A reused saved run keeps the series trace of the run that
                # actually produced it (e.g. a Futures->Spot fallback). A later
                # request's policy never rewrites that trace, in the result,
                # the stored record, or the card built from either. A genuine
                # re-execution overwrites result_json without the trace keys
                # before returning, so it still records its own series below.
                assumed = saved.get("assumed_market")
                result["market_assumed"] = bool(assumed)
                result["assumed_market"] = assumed
                result["market_fallback"] = bool(saved.get("market_fallback"))
                return result
            # Whenever the signal has no market of its own, report the series actually used (the provider falls back to
            # SPOT when no assumption is configured), so the card never claims a market the replay did not use.
            assumed = None if signal.market else (used or "SPOT")
            result["market_assumed"] = bool(assumed)
            result["assumed_market"] = assumed
            result["market_fallback"] = fell_back
            # Persist the series actually used on the run itself: a later
            # duplicate card reads the stored record, and a transient return
            # value left it saying the market was unspecified.
            if run is not None:
                run.result_json = {**saved, "assumed_market": assumed, "market_fallback": fell_back}
                session.flush()
        return result

    def _replay_g6_checked(
        self,
        session: Session,
        *,
        signal_id: int,
        materialization_id: int,
        start: datetime,
        replay_end: datetime,
        interval: str = "1m",
        limit: int = 1500,
        provider=None,
        retry_of_fingerprint: str | None = None,
        reprocess_of_run_id: int | None = None,
    ) -> dict:
        self._g5_materialization(session, signal_id=signal_id, materialization_id=materialization_id)
        signal, _, _, target_levels = self._signal_levels(session, signal_id)
        source_lifecycle = self._source_lifecycle(session, signal_id=signal_id)

        # ✅ FIXED (Future Replay Boundary): clamp requested end to 'now' before
        # it flows into the planner/provider. Everything downstream uses end_utc.
        start_utc = self._utc(start)
        requested_replay_end = self._utc(replay_end)
        effective_replay_end = min(
            requested_replay_end,
            datetime.now(timezone.utc),
        )
        end_utc = effective_replay_end

        if start_utc >= end_utc:
            raise HistoricalSignalValidationError("Replay window is invalid or in the future")
        if provider is None:
            from capitalguard.infrastructure.market.historical_ohlcv_provider import BinanceHistoricalOhlcvProvider
            provider = BinanceHistoricalOhlcvProvider()
        relative_basis = self._relative_target_basis(signal)
        if relative_basis is not None:
            if (relative_basis.get("interval") != interval or relative_basis.get("study_end") != end_utc.isoformat()
                    or end_utc - start_utc > timedelta(minutes=1000)):
                raise HistoricalSignalValidationError("Relative target requires its original bounded proof window")
        if relative_basis is None and interval == "1m" and hasattr(provider, "fetch_daily") and hasattr(provider, "fetch_minute_day"):
            return self._replay_g6_annual_adaptive(session, signal_id=signal_id, materialization_id=materialization_id, start=start_utc, replay_end=end_utc, limit=limit, provider=provider, retry_of_fingerprint=retry_of_fingerprint, reprocess_of_run_id=reprocess_of_run_id)
        run, created = self._get_or_create_run(session, signal_id=signal_id, materialization_id=materialization_id, start=start_utc, replay_end=end_utc, interval=interval, limit=limit, retry_of_fingerprint=retry_of_fingerprint, reprocess_of_run_id=reprocess_of_run_id)
        if not created and run.status == "REPLAY_PARTIAL" and str(run.failure_reason or "") == NO_EVIDENCE_REASON:
            # An empty fetch is a transient state (no completed candle yet), not a result: retry instead of serving it forever.
            logging.getLogger(__name__).warning("replay retry after empty fetch: interval=%s", interval)
            run.status = "RUNNING"; run.failure_reason = None; run.failed_at = None
            run.coverage_status = None; run.coverage_ratio = None; run.quality_status = "UNASSESSED"
        elif not created and run.status in {"COMPLETED", "COMPLETED_UNVERIFIABLE", "REPLAY_PARTIAL"}:
            events = session.execute(select(HistoricalSignalEvent).where(HistoricalSignalEvent.replay_run_id == run.id).order_by(HistoricalSignalEvent.event_timestamp, HistoricalSignalEvent.id)).scalars().all()
            return {"run": run, "events": events, "status": run.status, "replayed": True}
        if provider is None:
            from capitalguard.infrastructure.market.historical_ohlcv_provider import BinanceHistoricalOhlcvProvider
            provider = BinanceHistoricalOhlcvProvider()
        coverage: HistoricalCoverage
        try:
            if hasattr(provider, "fetch_with_coverage"):
                candles, endpoint, coverage = provider.fetch_with_coverage(asset=self._provider_symbol(signal), market=self._fetch_market(signal), interval=interval, start=start_utc, end=end_utc, limit=limit)
            else:
                candles, endpoint = provider.fetch(asset=self._provider_symbol(signal), market=self._fetch_market(signal), interval=interval, start=start_utc, end=end_utc, limit=limit)
                coverage = self._coverage_from_candles(start=start_utc, end=end_utc, interval=interval, candles=candles)
        except Exception as exc:
            from capitalguard.infrastructure.market.binance_client import HistoricalMarketProviderError
            if not isinstance(exc, HistoricalMarketProviderError): raise
            run.status = "FAILED"; run.failure_reason = str(exc)[:500]; run.failed_at = datetime.now(timezone.utc); run.quality_status = "UNVERIFIED"; session.flush()
            return {"run": run, "events": [], "status": "FAILED", "failure_reason": str(exc)}
        if not candles:
            logging.getLogger(__name__).warning("replay empty fetch: asset=%s market=%s interval=%s start=%s end=%s", self._provider_symbol(signal), self._fetch_market(signal), interval, start_utc.isoformat(), end_utc.isoformat())
            run.coverage_status = CoverageStatus.UNAVAILABLE.value; run.coverage_ratio = 0.0; run.status = "REPLAY_PARTIAL"; run.failure_reason = NO_EVIDENCE_REASON; run.failed_at = datetime.now(timezone.utc); run.quality_status = "UNVERIFIED"; session.flush()
            return {"run": run, "events": [], "status": run.status, "failure_reason": run.failure_reason}
        fetched_at = datetime.now(timezone.utc)
        run.coverage_status = coverage.status.value; run.coverage_ratio = coverage.coverage_ratio; run.actual_start = coverage.actual_start; run.actual_end = coverage.actual_end
        run.provider = sorted({candle.data_source for candle in candles if candle.data_source})[0] if candles else None; run.provider_endpoint = endpoint; run.data_source = run.provider
        run.provider_metadata = {"provider": run.provider, "provider_version": "UNVERIFIED", "endpoint": endpoint, "interval": interval, "limit": limit, "data_as_of_status": "UNVERIFIABLE", "coverage_status": coverage.status.value, "coverage_ratio": coverage.coverage_ratio, "requested_start": start_utc.isoformat(), "requested_end": end_utc.isoformat(), "actual_start": coverage.actual_start.isoformat() if coverage.actual_start else None, "actual_end": coverage.actual_end.isoformat() if coverage.actual_end else None, "expected_candles": coverage.expected_candles, "actual_candles": coverage.actual_candles, "gaps": [[gap_start.isoformat(), gap_end.isoformat()] for gap_start, gap_end in coverage.gaps]}
        run.fetched_at = fetched_at; run.data_as_of_status = "UNVERIFIABLE"
        events = self.replay_candles(session, signal_id=signal_id, candles=candles, replay_end=end_utc, interval=interval, provider_endpoint=endpoint, replay_run_id=run.id, fetched_at=fetched_at, data_as_of_status=run.data_as_of_status, refresh_ranking=False, resolver_client=getattr(provider, "client", None), stop_close_tf=self._stop_close_tf(session, signal_id, materialization_id))
        evidence = session.execute(select(HistoricalMarketEvidence).where(HistoricalMarketEvidence.replay_run_id == run.id)).scalars().first()
        run.dataset_hash = evidence.artifact_hash if evidence else self._artifact_hash(self._artifact_payload(signal_id=signal_id, asset=signal.asset, market=signal.market, interval=interval, candles=candles, replay_end=end_utc, provider_endpoint=endpoint))
        run.ambiguity_status = "AMBIGUOUS" if any(event.replay_status == "AMBIGUOUS" for event in events) else "NONE"; run.quality_status = "UNVERIFIABLE" if run.ambiguity_status in {"AMBIGUOUS", "INFERRED"} or run.data_as_of_status != "VERIFIED" else "UNASSESSED"

        # Lifecycle-First Termination: a financially terminal trade remains terminal
        # even when the provider could not cover the remainder of the requested window.
        event_types = [str(getattr(event, "event_type", "")) for event in events]
        target_count = len(target_levels)
        hit_targets = {
            int(event_type[2:])
            for event_type in event_types
            if event_type.startswith("TP") and event_type[2:].isascii() and event_type[2:].isdigit()
        }
        if "SL" in event_types:
            lifecycle_state = "CLOSED_STOP"
            lifecycle_terminal_event = next((event for event in reversed(events) if event.event_type == "SL"), None)
        elif target_count and len(hit_targets) >= target_count:
            lifecycle_state = "CLOSED_TARGETS"
            lifecycle_terminal_event = next((event for event in reversed(events) if event.event_type.startswith("TP") and event.event_type[2:].isascii() and event.event_type[2:].isdigit()), None)
        elif "CLOSE" in event_types:
            lifecycle_state = "FINAL_CLOSE"
            lifecycle_terminal_event = next((event for event in reversed(events) if event.event_type == "CLOSE"), None)
        else:
            lifecycle_state = "ACTIVE" if "ACTIVATED" in event_types else "NOT_ACTIVATED"
            lifecycle_terminal_event = None

        # OHLCV collision is financially terminal but intra-candle ordering is unknowable.
        # Preserve factual coverage while classifying the lifecycle as an unverifiable close.
        if "AMBIGUOUS" in event_types:
            lifecycle_state = "CLOSED_UNVERIFIABLE"
            lifecycle_terminal_event = next(
                (event for event in reversed(events) if event.event_type == "AMBIGUOUS"),
                None,
            )

        terminal_states = {"CLOSED_TARGETS", "CLOSED_STOP", "FINAL_CLOSE", "CLOSED_UNVERIFIABLE"}
        resolution_quality = (
            "VERIFIED"
            if lifecycle_terminal_event is not None and getattr(lifecycle_terminal_event, "replay_status", None) == "VERIFIED"
            else "UNVERIFIABLE"
        )

        if lifecycle_state in terminal_states:
            run.status = "COMPLETED" if resolution_quality == "VERIFIED" else "COMPLETED_UNVERIFIABLE"
            run.termination_reason = "LIFECYCLE_COMPLETED"
            run.exit_timestamp = getattr(lifecycle_terminal_event, "event_timestamp", None)
        elif lifecycle_state == "NOT_ACTIVATED" and coverage.status == CoverageStatus.FULL:
            run.status = "COMPLETED"
            run.termination_reason = "HORIZON_REACHED_UNTRIGGERED"
            run.exit_timestamp = end_utc
        else:
            # Never say "still open" for a trade whose entry was never touched: name what is true.
            run.status = "REPLAY_PARTIAL"
            if lifecycle_state == "NOT_ACTIVATED":
                run.termination_reason = "DATA_TRUNCATED_NOT_ACTIVATED"
                run.exit_timestamp = None   # nothing was entered, so nothing exited; the data end is in result_json.coverage.actual_end
            else:
                run.termination_reason = "DATA_TRUNCATED_WHILE_ACTIVE"
                run.exit_timestamp = coverage.actual_end

        run.result_json = {"event_ids": [event.id for event in events], "event_count": len(events), "events": [{"id": event.id, "type": event.event_type, "timestamp": event.event_timestamp.isoformat(), "price": str(event.price) if event.price is not None else None, "replay_status": event.replay_status, "confidence": str(event.event_confidence), "data": event.event_data} for event in events], "evidence_id": evidence.id if evidence else None, "ambiguity_status": run.ambiguity_status, "lifecycle_status": lifecycle_state, "resolution_quality": resolution_quality, "activation_risk": bool(lifecycle_state == "NOT_ACTIVATED" and coverage.status != CoverageStatus.FULL), "entry_ambiguity": bool(lifecycle_state == "NOT_ACTIVATED" and coverage.status != CoverageStatus.FULL), "termination_reason": run.termination_reason, "exit_timestamp": run.exit_timestamp.isoformat() if run.exit_timestamp else None, "coverage": {"status": coverage.status.value, "ratio": coverage.coverage_ratio, "requested_start": start_utc.isoformat(), "requested_end": end_utc.isoformat(), "actual_start": coverage.actual_start.isoformat() if coverage.actual_start else None, "actual_end": coverage.actual_end.isoformat() if coverage.actual_end else None, "expected_candles": coverage.expected_candles, "actual_candles": coverage.actual_candles, "gaps": [[gap_start.isoformat(), gap_end.isoformat()] for gap_start, gap_end in coverage.gaps]}, "source_lifecycle": source_lifecycle}
        run.completed_at = datetime.now(timezone.utc); session.flush()
        return {"run": run, "events": events, "status": run.status, "replayed": not created, "coverage": coverage, "measurement_candles": candles}

    def replay(self, session: Session, *, signal_id: int, observations: Iterable[MarketObservation], replay_end: datetime, replay_run_id: int | None = None, refresh_ranking: bool = False) -> list[HistoricalSignalEvent]:
        signal, entry, stop, target_levels = self._signal_levels(session, signal_id); end_time = self._utc(replay_end); normalized=[]
        if self._relative_target_basis(signal) is not None:
            raise HistoricalSignalValidationError("Relative target requires the verified historical candle path")
        for observation in observations:
            timestamp=self._utc(observation.as_of); price=self._decimal(observation.price)
            if price is None or price <= 0: raise HistoricalSignalValidationError("Market observation price must be positive")
            if timestamp > end_time: raise HistoricalSignalValidationError("Market observation is after replay_end")
            if observation.asset.upper() != self._provider_symbol(signal).upper(): continue
            if signal.market and observation.market and observation.market.upper() != signal.market.upper(): continue
            normalized.append(MarketObservation(observation.asset.upper(), observation.market, timestamp, price, observation.data_source))
        normalized.sort(key=lambda item: item.as_of); events=[]; activated=False; closed=False; hit_targets=set(); dedup_prefix=f"g6:{replay_run_id}" if replay_run_id is not None else f"replay:{signal.id}"; clock=SimulationClock(self._utc(signal.decision_timestamp))
        for observation in normalized:
            clock.advance_to(observation.as_of)
            if observation.as_of < self._utc(signal.decision_timestamp) or closed: continue
            if not activated and entry is not None and self._hit(signal.side, observation.price, entry):
                events.append(self.signal_service.record_event(session, signal_id=signal.id, event_type="ACTIVATED", event_timestamp=clock.current_time, market_as_of=clock.current_time, data_source=observation.data_source, price=observation.price, replay_status="VERIFIED", event_confidence="1.0000", event_data={"replay_end": end_time.isoformat(), "replay_run_id": replay_run_id}, dedup_key=f"{dedup_prefix}:ACTIVATED", replay_run_id=replay_run_id, refresh_ranking=refresh_ranking)); activated=True
            if not activated: continue
            if stop is not None and self._stop_hit(signal.side, observation.price, stop):
                events.append(self.signal_service.record_event(session, signal_id=signal.id, event_type="SL", event_timestamp=clock.current_time, market_as_of=clock.current_time, data_source=observation.data_source, price=stop, replay_status="VERIFIED", event_confidence="1.0000", event_data={"replay_end": end_time.isoformat(), "replay_run_id": replay_run_id}, dedup_key=f"{dedup_prefix}:SL", replay_run_id=replay_run_id, refresh_ranking=refresh_ranking)); closed=True; continue
            for index, level in enumerate(target_levels, start=1):
                if index in hit_targets or not self._hit(signal.side, observation.price, level): continue
                events.append(self.signal_service.record_event(session, signal_id=signal.id, event_type=f"TP{index}", event_timestamp=clock.current_time, market_as_of=clock.current_time, data_source=observation.data_source, price=level, replay_status="VERIFIED", event_confidence="1.0000", event_data={"target_index": index, "replay_end": end_time.isoformat(), "replay_run_id": replay_run_id}, dedup_key=f"{dedup_prefix}:TP{index}", replay_run_id=replay_run_id, refresh_ranking=refresh_ranking)); hit_targets.add(index)
            if target_levels and len(hit_targets)==len(target_levels): closed=True
        return events

    def _first_open_after(self, candles, decision_time):
        # The reference price exists only when the decision candle itself is in the data (first candle at or after the
        # decision time, no more than two minutes later). A later day's candle never stands in for it.
        eligible = [c for c in candles if decision_time <= self._utc(c.open_time) <= decision_time + timedelta(minutes=2)]
        return min(eligible, key=lambda c: self._utc(c.open_time)).open if eligible else None

    @staticmethod
    def _coarse_to_fine_candles(candles: list[MarketCandle], *, side: str | None, entry: Decimal | None, stop: Decimal | None, target_levels: list[Decimal], reference_price: Decimal | None = None, entry2: Decimal | None = None) -> list[MarketCandle]:
        """1D -> 1H -> 1m traversal over already-fetched OHLCV with directional level semantics."""
        if not candles:
            return []
        direction = str(side or "").upper()
        if direction not in {"LONG", "SHORT"}:
            return []

        days: dict[object, list[MarketCandle]] = {}
        for candle in candles:
            timestamp = candle.open_time.astimezone(timezone.utc)
            days.setdefault(timestamp.date(), []).append(candle)

        def range_touches(high: Decimal, low: Decimal, level: Decimal, *, is_stop: bool = False) -> bool:
            # The shared touch rule (ج): one implementation for candle and high/low shapes.
            if is_stop:
                return HistoricalMarketReplayService._range_stop_hit(direction, high, low, level)
            return HistoricalMarketReplayService._range_target_hit(direction, high, low, level)

        first_open = sorted(candles, key=lambda item: item.open_time)[0].open
        ref = reference_price  # None = reference unknown: containment only, no immediate/limit split
        immediate = entry_is_immediate(direction, entry, ref)

        def range_contains(high: Decimal, low: Decimal, level: Decimal) -> bool:
            # Same rule as entry_fill_decision, so pruning and replay cannot disagree.
            return True if immediate else entry_reached(direction, level, ref, high=high, low=low)

        def opens_beyond_stop(candle) -> bool:
            # A candle that opens past the stop before any fill invalidates the order; its hour must reach the
            # replay loop even when the entry is nowhere in that hour's range (the #88/#126/#123 gap-fill bug).
            # Only when the post-time price was on the valid side of the stop: when the market already sits
            # beyond the stop (the 98k pending order), the stop cannot gate an order that never activated.
            if stop is None or not (ref is None or (direction == "LONG" and ref > stop) or (direction == "SHORT" and ref < stop)):
                return False
            return candle.open <= stop if direction == "LONG" else candle.open >= stop

        selected: list[MarketCandle] = []
        activated = False
        for day in sorted(days):
            day_candles = sorted(days[day], key=lambda item: item.open_time)
            day_high = max(c.high for c in day_candles)
            day_low = min(c.low for c in day_candles)
            if not activated:
                if entry is None or (not range_contains(day_high, day_low, entry)
                                     and not (stop is not None and range_touches(day_high, day_low, stop, is_stop=True))
                                     and not any(opens_beyond_stop(c) for c in day_candles)):
                    continue
            else:
                relevant = False
                if stop is not None and range_touches(day_high, day_low, stop, is_stop=True):
                    relevant = True
                if any(range_touches(day_high, day_low, level) for level in target_levels):
                    relevant = True
                if entry2 is not None and range_touches(day_high, day_low, entry2, is_stop=True):
                    relevant = True
                if not relevant:
                    continue

            hours: dict[int, list[MarketCandle]] = {}
            for candle in day_candles:
                hours.setdefault(candle.open_time.astimezone(timezone.utc).hour, []).append(candle)
            for hour in sorted(hours):
                hour_candles = sorted(hours[hour], key=lambda item: item.open_time)
                high = max(c.high for c in hour_candles)
                low = min(c.low for c in hour_candles)
                if not activated:
                    contains_entry = entry is not None and range_contains(high, low, entry)
                    # A pre-entry stop touch must reach the loop too: it
                    # invalidates a touch stop, and its tf-boundary close
                    # is the only proof for a close-conditioned stop.
                    stop_touch = stop is not None and range_touches(high, low, stop, is_stop=True)
                    if not contains_entry and not stop_touch and not any(opens_beyond_stop(c) for c in hour_candles):
                        continue
                    selected.extend(hour_candles)
                    if contains_entry:
                        activated = True
                    continue

                stop_touch = stop is not None and range_touches(high, low, stop, is_stop=True)
                target_touch = any(range_touches(high, low, level) for level in target_levels)
                entry2_touch = entry2 is not None and range_touches(high, low, entry2, is_stop=True)
                if stop_touch or target_touch or entry2_touch:
                    selected.extend(hour_candles)
        return sorted(selected, key=lambda item: item.open_time)

    def replay_candles(self, session: Session, *, signal_id: int, candles: Iterable[MarketCandle], replay_end: datetime, interval: str = "1m", provider_endpoint: str | None = None, replay_run_id: int | None = None, fetched_at: datetime | None = None, data_as_of_status: str = "UNVERIFIABLE", refresh_ranking: bool = False, resolver_client=None, initial_state: LifecycleState | None = None, stop_close_tf: timedelta | None = None) -> list[HistoricalSignalEvent]:
        self._pre_fill_invalidated = False
        signal, entry, stop, target_levels = self._signal_levels(session, signal_id); end_time=self._utc(replay_end); normalized=[]
        close_tf = stop_close_tf if stop_close_tf is not None else self._stop_close_tf(session, signal_id)
        if initial_state is not None:
            stop = initial_state.current_stop if initial_state.current_stop is not None else stop
        for candle in candles:
            timestamp=self._utc(candle.open_time)
            if timestamp > end_time:
                raise HistoricalSignalValidationError(
                    "Market candle is after replay_end", reason=HistoricalValidationReason.CANDLE_AFTER_REPLAY_END,
                )
            if candle.asset.upper() != self._provider_symbol(signal).upper(): continue
            if signal.market and candle.market and candle.market.upper() != signal.market.upper(): continue
            values=[self._decimal(value) for value in (candle.open,candle.high,candle.low,candle.close)]
            volume=self._decimal(candle.volume)
            # Prices must be positive. A minute with no trades is a real candle with volume 0 (the provider returns them
            # as they are); only a missing or negative volume is invalid.
            if any(value is None or value <= 0 for value in values) or volume is None or volume < 0:
                raise HistoricalSignalValidationError(
                    "OHLCV candle values must be positive", reason=HistoricalValidationReason.INVALID_OHLCV_VALUES,
                )
            normalized.append(candle)
        normalized.sort(key=lambda item:self._utc(item.open_time))
        # Only completed candles decide anything: a candle still forming (its close is after the fetch time) carries a
        # partial high/low and must not produce a fill, a target, or a stop.
        completion_ref = fetched_at or datetime.now(timezone.utc)
        candle_step = interval_delta(interval)
        # The step comes from the candles themselves (smallest gap between consecutive open times), not from the label.
        _opens = sorted({self._utc(c.open_time) for c in normalized})
        _gaps = [b - a for a, b in zip(_opens, _opens[1:]) if b > a]
        if _gaps:
            candle_step = min(_gaps)
        # A candle's own duration is the declared interval, never the gap
        # to the next returned candle: sparse minutes (only the xx:59
        # boundary closes, 4h apart) still end one minute after they open,
        # so the 03:59 minute closes the 04:00 H4 boundary. Deriving the
        # end from the observed gap missed that proven close and let a
        # later entry fill. min() keeps a finer actual series (minute
        # candles under an hourly label) at its real duration; candle_step
        # stays the observed spacing for completion/coarse evidence.
        candle_duration = min(candle_step, interval_delta(interval))
        normalized = [c for c in normalized if self.candle_is_closed(self._utc(c.open_time), candle_step, completion_ref)]
        relative_basis = self._relative_target_basis(signal)
        if relative_basis is not None:
            from .historical_target_observations import prove_stopped_relative_basis
            terms = relative_basis.get("terms") or {}
            reproduced = prove_stopped_relative_basis(
                terms=terms, candles=normalized, decision_time=self._utc(signal.decision_timestamp),
                replay_end=end_time, evidence_as_of=completion_ref, interval=interval, coverage="FULL",
            )
            if (replay_run_id is None or initial_state is not None or reproduced is None
                    or reproduced != {k: v for k, v in relative_basis.items() if k != "terms"}
                    or not target_levels or self._decimal(reproduced["effective_target"]) != target_levels[0]):
                raise HistoricalSignalValidationError("Relative target evidence did not reproduce the original entry basis")
            normalized = [c for c in normalized if self._utc(c.open_time) + interval_delta(interval) <= end_time]
        events=[]; activated=bool(initial_state.activated) if initial_state is not None else False; closed=False; hit_targets=set(initial_state.hit_target_indices) if initial_state is not None else set(); dedup_prefix=f"g6:{replay_run_id}" if replay_run_id is not None else f"replay:{signal.id}"; decision_time=self._utc(signal.decision_timestamp); clock=SimulationClock(decision_time)
        eligible_source=[candle for candle in normalized if self._utc(candle.open_time)>=decision_time]
        _first = min(eligible_source, key=lambda item:self._utc(item.open_time)) if eligible_source else None
        _in_window = _first is not None and self._utc(_first.open_time) <= decision_time + max(candle_step * 2, timedelta(minutes=2))
        reference_price = initial_state.reference_price if initial_state is not None and initial_state.reference_price is not None else (_first.open if _in_window else None)
        # Price plausibility (Waffar TLM #8): an entry 10x or more away from the post-time price is a dropped-zero or
        # wrong-series reading, never a trade plan. Simulating it would fabricate touches on a different scale.
        if entry is not None and reference_price is not None and reference_price > 0:
            ratio = entry / reference_price
            if ratio > 10 or ratio < self._decimal("0.1"):
                raise HistoricalSignalValidationError(
                    "SANITY_ENTRY_IMPLAUSIBLE: the entry is 10x or more away from the post-time price; a dropped-zero or wrong-series reading is never simulated",
                    reason=HistoricalValidationReason.ENTRY_IMPLAUSIBLE,
                )
        decision_candle_time = (self._utc(_first.open_time) if _in_window else None) if not (initial_state is not None and initial_state.reference_price is not None) else None
        entry_levels=self._entry_levels(session, signal.id, entry); entry2=entry_levels[1][0] if entry_levels else None
        _weights_conflicting=self._entry_weights_conflicting(session, signal.id) if entry_levels else False
        _filled_legs=(set(getattr(initial_state, "filled_entry_legs", ()) or ()) | ({2} if getattr(initial_state, "entry2_filled", False) else set())) if initial_state is not None else set()
        entry2_cancelled=bool(hit_targets) and len(_filled_legs) < max(0, len(entry_levels) - 1)
        eligible_candles=sorted(eligible_source, key=lambda item:self._utc(item.open_time)) if initial_state is not None and initial_state.activated else self._coarse_to_fine_candles(eligible_source, side=signal.side, entry=entry, stop=stop, target_levels=target_levels, reference_price=reference_price, entry2=entry2); ambiguity_status="NONE"
        market_evidence=self._record_market_evidence(session, signal_id=signal.id, asset=signal.asset, market=signal.market, interval=interval, candles=normalized, replay_end=end_time, provider_endpoint=provider_endpoint, replay_run_id=replay_run_id, fetched_at=fetched_at, data_as_of_status=data_as_of_status, ambiguity_status=ambiguity_status, quality_status="UNASSESSED")
        # F-02b: a missing candle hides what price did there (a stop or target may have been hit). Once the series has a
        # hole after the decision, no later event can be VERIFIED: the outcome depends on unseen prices. Such events are
        # kept (the lifecycle still closes) but marked UNVERIFIED so they never enter analyst reputation.
        # The gap test uses the interval's expected step: candle_step is the smallest OBSERVED gap, so a series with no
        # consecutive pair on the base step (10:00, 13:00 or 10:00, 12:00, 14:00) would otherwise look gap-free.
        _gap_step = candle_duration
        _src_times = sorted({self._utc(c.open_time) for c in eligible_source})
        _first_gap_time = next((b for a, b in zip(_src_times, _src_times[1:]) if b - a > _gap_step), None)
        # The first post-decision candle must also be on time: a missing opening candle hides the first move.
        if _first_gap_time is None and initial_state is None and _src_times and _src_times[0] - decision_time > _gap_step:
            _first_gap_time = _src_times[0]
        def _event_status(event_time):
            return "UNVERIFIED" if _first_gap_time is not None and event_time >= _first_gap_time else "VERIFIED"
        for candle in eligible_candles:
            clock.advance_to(self._utc(candle.open_time)); candle_time=clock.current_time
            if closed: continue
            _stop_gates_pending = stop is not None and (reference_price is None or (str(signal.side or "").upper()=="LONG" and reference_price > stop) or (str(signal.side or "").upper()=="SHORT" and reference_price < stop))
            if not activated and close_tf is None and _stop_gates_pending and ((str(signal.side or "").upper()=="LONG" and candle.open<=stop) or (str(signal.side or "").upper()=="SHORT" and candle.open>=stop)):
                closed=True; self._pre_fill_invalidated = True; continue  # touch stop: opens beyond it before any fill, no entry. A close-conditioned stop is never invalidated by an open/touch, only by its proven tf close (below).
            if (not activated and close_tf is None and _stop_gates_pending
                    and self._candle_stop_hit(signal.side, candle, stop)
                    and not entry_reached(signal.side, entry, reference_price, high=candle.high, low=candle.low)):
                # Owner decision 4 / unified contract: a stop touched before
                # entry invalidates the plan; no later entry resurrects it.
                # (Entry+stop in one candle keeps the existing pessimistic
                # same-candle handling below; a close-conditioned stop is
                # judged only at its close, never by touch.)
                closed=True; self._pre_fill_invalidated = True; continue
            fill=None if activated else entry_fill_decision(signal.side, entry, reference_price, candle, is_decision_candle=(decision_candle_time is not None and self._utc(candle.open_time)==decision_candle_time))
            if not activated and fill is not None:
                events.append(self.signal_service.record_event(session, signal_id=signal.id, event_type="ACTIVATED", event_timestamp=candle_time, market_as_of=candle_time, data_source=candle.data_source, price=fill[1], replay_status=_event_status(candle_time), event_confidence="1.0000", event_data={"replay_end":end_time.isoformat(),"candle_rule":"OHLCV","fill_kind":fill[0],"fill_price":str(fill[1]),"candle_step_seconds":int(candle_step.total_seconds()),"coarse_series":candle_step>timedelta(hours=1),"reference_price":str(reference_price),**self._levels_event_data(entry_levels, _weights_conflicting),"market_evidence_ref":market_evidence.replay_run_ref if market_evidence else None,"replay_run_id":replay_run_id}, dedup_key=f"{dedup_prefix}:ACTIVATED", replay_run_id=replay_run_id, refresh_ranking=refresh_ranking)); activated=True
            if not activated:
                # Close-conditioned stop before any fill: only a proven
                # tf-boundary close beyond the stop invalidates the plan;
                # an open/touch beyond it earlier in the tf does not, and
                # a later entry after that close never resurrects it.
                if (close_tf is not None and _stop_gates_pending
                        and self._close_stop_hit(signal.side, candle, stop, closes_at=candle_time+candle_duration, tf=close_tf, step=candle_duration)):
                    closed=True; self._pre_fill_invalidated = True
                continue
            # Entry-candle target order (same rule as entry_zones / historical_target_observations):
            # a GAP_OPEN or IMMEDIATE fill is proven at the candle open, so a target later in that
            # candle may be taken; a TOUCH fill has no proven order against a target in the same
            # candle, so that target is not taken there and stays for a later candle. The stop
            # rule is unchanged. Already-activated positions (fill is None) are unaffected.
            # A candle opening exactly at the entry also proves the fill at its open (the
            # price is the entry at the first instant), so it is not an intra-candle touch.
            _targets_allowed = fill is None or fill[0] in ("GAP_OPEN", "IMMEDIATE") or (entry is not None and candle.open == entry)
            def _fill_entry2():
                # Fill every pending level this candle proves touched, in written
                # order. A gap open beyond a level fills at the open; a touch at
                # the level price. Callers guard the gap-beyond-stop case.
                for _n in range(2, len(entry_levels) + 1):
                    if _n in _filled_legs or entry2_cancelled:
                        continue
                    _leg_price, _leg_weight = entry_levels[_n - 1]
                    if not self._candle_stop_hit(signal.side, candle, _leg_price):
                        continue
                    _open = self._decimal(candle.open)
                    _crossed = _open is not None and ((str(signal.side or "").upper()=="LONG" and _open<_leg_price) or (str(signal.side or "").upper()=="SHORT" and _open>_leg_price))
                    _fill_price = _open if _crossed else _leg_price
                    events.append(self.signal_service.record_event(session,signal_id=signal.id,event_type=f"ENTRY{_n}",event_timestamp=candle_time,market_as_of=candle_time,data_source=candle.data_source,price=_fill_price,replay_status=_event_status(candle_time),event_confidence="1.0000",event_data={"entry_leg":_n,"weight_pct":str(_leg_weight) if _leg_weight is not None else None,"fill_kind":"GAP_OPEN" if _crossed else "TOUCH","fill_price":str(_fill_price),"planned_price":str(_leg_price),**self._levels_event_data(entry_levels, _weights_conflicting),"replay_end":end_time.isoformat(),"candle_rule":"OHLCV","market_evidence_ref":market_evidence.replay_run_ref if market_evidence else None,"replay_run_id":replay_run_id},dedup_key=f"{dedup_prefix}:ENTRY{_n}",replay_run_id=replay_run_id,refresh_ranking=refresh_ranking)); _filled_legs.add(_n)
            _pending_legs=[_n for _n in range(2, len(entry_levels) + 1) if _n not in _filled_legs]
            _entry2_pending = bool(_pending_legs) and not entry2_cancelled
            _entry2_touched = _entry2_pending and any(self._candle_stop_hit(signal.side, candle, entry_levels[_n - 1][0]) for _n in _pending_legs)
            if close_tf is not None:
                # The post stated a close-conditioned stop: targets inside the candle come first, the stop only at the tf close,
                # and the exit price is the actual close of that candle (owner rule).
                _raw_target_hits=[i for i, level in enumerate(target_levels, start=1) if i not in hit_targets and self._candle_target_hit(signal.side, candle, level)]
                for index in (_raw_target_hits if _targets_allowed else []):
                    level=target_levels[index-1]; _exit_px,_exit_rule=self._gap_exit(signal.side,candle.open,level,is_stop=False)
                    events.append(self.signal_service.record_event(session,signal_id=signal.id,event_type=f"TP{index}",event_timestamp=candle_time,market_as_of=candle_time,data_source=candle.data_source,price=_exit_px,replay_status=_event_status(candle_time),event_confidence="1.0000",event_data={"target_index":index,"target_level":str(level),"exit_price_rule":_exit_rule,"replay_end":end_time.isoformat(),"candle_rule":"OHLCV","market_evidence_ref":market_evidence.replay_run_ref if market_evidence else None,"replay_run_id":replay_run_id},dedup_key=f"{dedup_prefix}:TP{index}",replay_run_id=replay_run_id,refresh_ranking=refresh_ranking)); hit_targets.add(index)
                if hit_targets and _entry2_pending and not _entry2_touched: entry2_cancelled=True  # recorded target exit before any second-leg touch
                if target_levels and len(hit_targets)==len(target_levels): closed=True; continue
                if _entry2_touched and not hit_targets and not entry2_cancelled and (not _raw_target_hits or not _targets_allowed): _fill_entry2()  # an uncounted entry-candle target touch neither cancels nor blocks the proven leg-2 crossing
                if stop is not None and self._close_stop_hit(signal.side,candle,stop,closes_at=candle_time+candle_duration,tf=close_tf,step=candle_duration):
                    events.append(self.signal_service.record_event(session,signal_id=signal.id,event_type="SL",event_timestamp=candle_time,market_as_of=candle_time,data_source=candle.data_source,price=candle.close,replay_status=_event_status(candle_time),event_confidence="1.0000",event_data={"replay_end":end_time.isoformat(),"candle_rule":"CLOSE_CONDITIONED_STOP","stop_close_tf_seconds":int(close_tf.total_seconds()),"stop_level":str(stop),"exit_price_rule":"ACTUAL_CLOSE","series_coarser_than_stop_tf":candle_duration>close_tf,"close_time":(candle_time+candle_duration).isoformat(),"stop_close_evidence":{"frame":f"{int(close_tf.total_seconds()//3600)}h" if close_tf<timedelta(days=1) else "1d","direction":"below" if str(signal.side or "").upper()=="LONG" else "above","level":str(stop),"verified_at":(candle_time+candle_duration).isoformat(),"exit_price":str(candle.close)},"market_evidence_ref":market_evidence.replay_run_ref if market_evidence else None,"replay_run_id":replay_run_id},dedup_key=f"{dedup_prefix}:SL",replay_run_id=replay_run_id,refresh_ranking=refresh_ranking)); closed=True
                continue
            stop_hit=stop is not None and self._candle_stop_hit(signal.side,candle,stop); _raw_target_hits=[index for index,level in enumerate(target_levels,start=1) if index not in hit_targets and self._candle_target_hit(signal.side,candle,level)]; target_hits=_raw_target_hits if _targets_allowed else []
            if _entry2_pending and target_hits and not stop_hit and not _entry2_touched:
                entry2_cancelled=True  # proven target exit first: the second leg is cancelled, never filled after
            elif _entry2_touched and (not _raw_target_hits or not _targets_allowed) and not hit_targets:
                # Continuous market: reaching the stop crosses leg 2 first, so it fills on the full
                # position. A candle opening beyond the stop gaps over leg 2: no fill is invented.
                _gap_open = stop is not None and ((str(signal.side or "").upper()=="LONG" and candle.open<=stop) or (str(signal.side or "").upper()=="SHORT" and candle.open>=stop))
                if not (stop_hit and _gap_open): _fill_entry2()
            if stop_hit and target_hits and replay_run_id is None:
                if _entry2_touched and not hit_targets and not ((str(signal.side or "").upper()=="LONG" and candle.open<=stop) or (str(signal.side or "").upper()=="SHORT" and candle.open>=stop)): _fill_entry2()
                _exit_px,_exit_rule=self._gap_exit(signal.side,candle.open,stop,is_stop=True)
                events.append(self.signal_service.record_event(session,signal_id=signal.id,event_type="SL",event_timestamp=candle_time,market_as_of=candle_time,data_source=candle.data_source,price=_exit_px,replay_status=_event_status(candle_time),event_confidence="1.0000",event_data={"replay_end":end_time.isoformat(),"candle_rule":"PESSIMISTIC_SL_FIRST","stop_level":str(stop),"exit_price_rule":_exit_rule,"market_evidence_ref":market_evidence.replay_run_ref if market_evidence else None,"replay_run_id":replay_run_id},dedup_key=f"{dedup_prefix}:SL",replay_run_id=replay_run_id,refresh_ranking=refresh_ranking)); closed=True; continue
            if stop_hit and target_hits and replay_run_id is not None:
                if self.intra_candle_resolver is None and resolver_client is not None and hasattr(resolver_client,"fetch_agg_trades"): self.intra_candle_resolver=IntraCandleResolver(resolver_client)
                if self.intra_candle_resolver is None:
                    ambiguity_status="AMBIGUOUS"
                    events.append(self.signal_service.record_event(session,signal_id=signal.id,event_type="AMBIGUOUS",event_timestamp=candle_time,market_as_of=candle_time,data_source=candle.data_source,price=None,replay_status="AMBIGUOUS",event_confidence="0.0000",event_data={"replay_end":end_time.isoformat(),"candle_rule":"NO_FINE_GRAIN_PROVIDER","possible_events":["SL",*[f"TP{index}" for index in target_hits]],"high":str(candle.high),"low":str(candle.low),"market_evidence_ref":market_evidence.replay_run_ref if market_evidence else None,"replay_run_id":replay_run_id},dedup_key=f"{dedup_prefix}:AMBIGUOUS:{candle_time.isoformat()}",replay_run_id=replay_run_id,refresh_ranking=refresh_ranking)); closed=True; continue
                resolution=self.intra_candle_resolver.resolve(symbol=self._provider_symbol(signal),market=self._fetch_market(signal),side=str(signal.side or ""),candle_open=candle_time,candle_close=candle_time+interval_delta(interval),stop=stop,target_levels=list(enumerate(target_levels,start=1)),candle_high=candle.high,candle_low=candle.low); event_type=resolution.event
                if event_type not in ("SL",) and not (event_type.startswith("TP") and event_type[2:].isascii() and event_type[2:].isdigit() and 1 <= int(event_type[2:]) <= len(target_levels)):
                    # AMBIGUOUS (or NONE) from the resolver: the stop/target order could not be
                    # proven. Record honest ambiguity and close with no invented outcome,
                    # never crash parsing it as a target index.
                    ambiguity_status="AMBIGUOUS"; _possible=(resolution.details or {}).get("possible_events") or ["SL",*[f"TP{index}" for index in target_hits]]
                    events.append(self.signal_service.record_event(session,signal_id=signal.id,event_type="AMBIGUOUS",event_timestamp=candle_time,market_as_of=candle_time,data_source=candle.data_source,price=None,replay_status="AMBIGUOUS",event_confidence="0.0000",event_data={"replay_end":end_time.isoformat(),"candle_rule":resolution.resolution,"resolution":resolution.resolution,"reason":resolution.reason,"possible_events":_possible,"resolution_details":resolution.details,"high":str(candle.high),"low":str(candle.low),"market_evidence_ref":market_evidence.replay_run_ref if market_evidence else None,"replay_run_id":replay_run_id},dedup_key=f"{dedup_prefix}:AMBIGUOUS:{candle_time.isoformat()}",replay_run_id=replay_run_id,refresh_ranking=refresh_ranking)); closed=True; continue
                _lvl=stop if event_type=="SL" else target_levels[int(event_type[2:])-1]; event_price,_exit_rule=self._gap_exit(signal.side,candle.open,_lvl,is_stop=event_type=="SL"); replay_status=_event_status(candle_time) if resolution.resolution=="VERIFIED_EVENT" else "INFERRED"; ambiguity_status="NONE" if resolution.resolution=="VERIFIED_EVENT" else "INFERRED"
                if event_type=="SL" and _entry2_touched and not hit_targets and not ((str(signal.side or "").upper()=="LONG" and candle.open<=stop) or (str(signal.side or "").upper()=="SHORT" and candle.open>=stop)): _fill_entry2()
                # ✅ RESTORED (D2): both keys preserved for backward compatibility with existing consumers.
                events.append(self.signal_service.record_event(session,signal_id=signal.id,event_type=event_type,event_timestamp=candle_time,market_as_of=candle_time,data_source=candle.data_source,price=event_price,replay_status=replay_status,event_confidence=str(resolution.confidence),event_data={"replay_end":end_time.isoformat(),"candle_rule":resolution.resolution,"resolution":resolution.resolution,"reason":resolution.reason,"resolution_details":resolution.details,"exit_price_rule":_exit_rule,("stop_level" if event_type=="SL" else "target_level"):str(_lvl),"market_evidence_ref":market_evidence.replay_run_ref if market_evidence else None,"replay_run_id":replay_run_id},dedup_key=f"{dedup_prefix}:{event_type}:{candle_time.isoformat()}",replay_run_id=replay_run_id,refresh_ranking=refresh_ranking)); closed=True; continue
            if stop_hit:
                if _raw_target_hits and not target_hits and _entry2_touched and not hit_targets and not ((str(signal.side or "").upper()=="LONG" and candle.open<=stop) or (str(signal.side or "").upper()=="SHORT" and candle.open>=stop)): _fill_entry2()  # proven crossing of leg 2 before the stop, on every path incl. G6
                _exit_px,_exit_rule=self._gap_exit(signal.side,candle.open,stop,is_stop=True)
                events.append(self.signal_service.record_event(session,signal_id=signal.id,event_type="SL",event_timestamp=candle_time,market_as_of=candle_time,data_source=candle.data_source,price=_exit_px,replay_status=_event_status(candle_time),event_confidence="1.0000",event_data={"replay_end":end_time.isoformat(),"candle_rule":"OHLCV","stop_level":str(stop),"exit_price_rule":_exit_rule,"market_evidence_ref":market_evidence.replay_run_ref if market_evidence else None,"replay_run_id":replay_run_id},dedup_key=f"{dedup_prefix}:SL",replay_run_id=replay_run_id,refresh_ranking=refresh_ranking)); closed=True; continue
            for index in target_hits:
                level=target_levels[index-1]; _exit_px,_exit_rule=self._gap_exit(signal.side,candle.open,level,is_stop=False)
                events.append(self.signal_service.record_event(session,signal_id=signal.id,event_type=f"TP{index}",event_timestamp=candle_time,market_as_of=candle_time,data_source=candle.data_source,price=_exit_px,replay_status=_event_status(candle_time),event_confidence="1.0000",event_data={"target_index":index,"target_level":str(level),"exit_price_rule":_exit_rule,"replay_end":end_time.isoformat(),"candle_rule":"OHLCV","market_evidence_ref":market_evidence.replay_run_ref if market_evidence else None,"replay_run_id":replay_run_id},dedup_key=f"{dedup_prefix}:TP{index}",replay_run_id=replay_run_id,refresh_ranking=refresh_ranking)); hit_targets.add(index)
            if target_levels and len(hit_targets)==len(target_levels): closed=True
        if market_evidence is not None:
            metadata=dict(market_evidence.metadata_json or {}); metadata["ambiguity_status"]=ambiguity_status; metadata["quality_status"]="UNVERIFIABLE" if ambiguity_status=="AMBIGUOUS" else "UNASSESSED"; market_evidence.metadata_json=metadata; session.flush()
        return events

    def replay_from_binance(self, session: Session, *, signal_id: int, start: datetime, replay_end: datetime, interval: str = "1m", limit: int = 1500, provider=None, replay_run_id: int | None = None, refresh_ranking: bool = False, fetched_at: datetime | None = None, data_as_of_status: str = "UNVERIFIABLE") -> list[HistoricalSignalEvent]:
        signal, _, _, _ = self._signal_levels(session, signal_id)
        if provider is None:
            from capitalguard.infrastructure.market.historical_ohlcv_provider import BinanceHistoricalOhlcvProvider
            provider=BinanceHistoricalOhlcvProvider()
        fetch_args = dict(asset=self._provider_symbol(signal), interval=interval, start=self._utc(start), end=self._utc(replay_end), limit=limit)
        candles, endpoint = [], None
        try:
            candles, endpoint = provider.fetch(market=self._fetch_market(signal), **fetch_args)
            primary_failed = False
        except Exception as exc:
            from capitalguard.infrastructure.market.binance_client import HistoricalMarketProviderError
            if not isinstance(exc, HistoricalMarketProviderError): raise
            primary_failed = True
            primary_exc = exc
        if (primary_failed or not candles) and not signal.market and self._fetch_market(signal) == "FUTURES":
            # Single-fetch entry point: the series is decided once, by this one fetch (no mixing possible).
            candles, endpoint = provider.fetch(market="SPOT", **fetch_args)
        elif primary_failed:
            raise primary_exc
        if not candles: raise HistoricalSignalValidationError("Historical candle provider returned no evidence")
        return self.replay_candles(session,signal_id=signal_id,candles=candles,replay_end=replay_end,interval=interval,provider_endpoint=endpoint,replay_run_id=replay_run_id,fetched_at=fetched_at,data_as_of_status=data_as_of_status,refresh_ranking=refresh_ranking)

# --- END OF FILE ---