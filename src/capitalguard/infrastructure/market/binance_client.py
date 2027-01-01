from __future__ import annotations

import csv
import gzip
import io
import random
import re
import time
import zipfile
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

import requests
from capitalguard.infrastructure.market.aggtrades_budget import aggtrades_budget
from capitalguard.infrastructure.observability.swallow import log_swallowed as _log_swallowed

BASE = "https://api.binance.com/api/v3"
SPOT_KLINES = f"{BASE}/klines"
FUTURES_KLINES = "https://fapi.binance.com/fapi/v1/klines"
SPOT_AGG_TRADES = f"{BASE}/aggTrades"
FUTURES_AGG_TRADES = "https://fapi.binance.com/fapi/v1/aggTrades"
SUPPORTED_INTERVALS = {"1m", "3m", "5m", "15m", "30m", "1h", "2h", "4h", "6h", "8h", "12h", "1d"}
MAX_KLINES_LIMIT = 1500
SYMBOL_PATTERN = re.compile(r"^[A-Z0-9]{5,20}$")
RETRYABLE_STATUS_CODES = {408, 429, 500, 502, 503, 504}

def _extract_binance_error_code(response) -> int | None:
    """Integer Binance error code from a response body, nothing else."""
    try:
        body = response.json()
    except Exception:
        return None
    if isinstance(body, dict) and isinstance(body.get("code"), int):
        return body["code"]
    return None

logger = logging.getLogger(__name__)


class HistoricalMarketProviderError(RuntimeError):
    """Raised when a historical candle source is unavailable or violates its contract."""


class HistoricalProviderThrottled(HistoricalMarketProviderError):
    """The provider asked us to wait (429/418, or an active shared gate). Carries the full
    requested wait in seconds; never retried in-process. The shared durable gate
    (ProviderThrottleStore) owns the wait across workers and restarts."""

    def __init__(self, message: str, *, retry_after: float | None = None, from_shared_gate: bool = False,
                 gate_unavailable: bool = False):
        super().__init__(message)
        self.retry_after = retry_after
        self.from_shared_gate = from_shared_gate
        self.gate_unavailable = gate_unavailable


class VisionArchiveAbsent(RuntimeError):
    """The Vision archive was checked and a required day is absent
    (HTTP 404).  This is proven absence, distinct from transport
    failure; callers may treat it as archive-unavailable proof."""


class VisionArchiveUnavailable(RuntimeError):
    """The Vision archive could not be read (transport, non-404
    status, malformed archive).  Never proof of absence."""


_THROTTLE_STORE = None


def _throttle_store():
    """Lazy shared gate; tests monkeypatch this accessor. Read failures fail open (no wait)."""
    global _THROTTLE_STORE
    if _THROTTLE_STORE is None:
        from capitalguard.infrastructure.market.provider_throttle import ProviderThrottleStore
        _THROTTLE_STORE = ProviderThrottleStore()
    return _THROTTLE_STORE


THROTTLE_STATUS_CODES = {429, 418}


@dataclass(frozen=True)
class BinanceHistoricalCandle:
    symbol: str
    market: str
    interval: str
    open_time: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    provider_endpoint: str
    # Binance kline field 6, inclusive. Metadata only; this alone does not prove finality.
    close_time_ms: int | None = None


class BinanceClient:
    def __init__(self, *, before_ohlcv_send=None, before_ohlcv_transport_retry=None):
        # Optional caller admission at the HTTP boundary. The default preserves every other path.
        self._before_ohlcv_send = before_ohlcv_send
        self._before_ohlcv_transport_retry = before_ohlcv_transport_retry

    def get_price(self, symbol: str) -> float:
        r = requests.get(f"{BASE}/ticker/price", params={"symbol": symbol}, timeout=10)
        r.raise_for_status()
        data = r.json()
        return float(data["price"])

    @staticmethod
    def _validate_historical_request(symbol: str, interval: str, start: datetime, end: datetime, limit: int) -> tuple[str, str, datetime, datetime]:
        normalized_symbol = symbol.strip().upper()
        normalized_interval = interval.strip()
        if not SYMBOL_PATTERN.fullmatch(normalized_symbol):
            raise HistoricalMarketProviderError("Historical candle symbol is invalid")
        if normalized_interval not in SUPPORTED_INTERVALS:
            raise HistoricalMarketProviderError("Historical candle interval is unsupported")
        if start.tzinfo is None or end.tzinfo is None:
            raise HistoricalMarketProviderError("Historical candle bounds must be timezone-aware")
        start_utc, end_utc = start.astimezone(timezone.utc), end.astimezone(timezone.utc)
        if start_utc >= end_utc:
            raise HistoricalMarketProviderError("Historical candle bounds are invalid")
        if not 1 <= limit <= MAX_KLINES_LIMIT:
            raise HistoricalMarketProviderError("Historical candle limit is out of range")
        return normalized_symbol, normalized_interval, start_utc, end_utc

    @staticmethod
    def _positive_decimal(value: object) -> Decimal:
        try:
            decimal = Decimal(str(value))
        except (InvalidOperation, ValueError) as exc:
            raise HistoricalMarketProviderError("Historical candle contains invalid numeric value") from exc
        if not decimal.is_finite() or decimal <= 0:
            raise HistoricalMarketProviderError("Historical candle contains non-positive numeric value")
        return decimal

    @staticmethod
    def _non_negative_decimal(value: object) -> Decimal:
        """Volume of a quiet minute is legitimately 0; only prices must be positive."""
        try:
            decimal = Decimal(str(value))
        except (InvalidOperation, ValueError) as exc:
            raise HistoricalMarketProviderError("Historical candle contains invalid numeric value") from exc
        if not decimal.is_finite() or decimal < 0:
            raise HistoricalMarketProviderError("Historical candle contains negative numeric value")
        return decimal

    def _gate_check(self, operation: str) -> None:
        """Refuse to start a request while the shared gate is active - and refuse blind sends when
        the cooldown state itself is unreadable: zero outbound calls either way (fail closed)."""
        from capitalguard.infrastructure.market.provider_throttle import ProviderThrottleUnavailable
        try:
            remaining = _throttle_store().remaining_seconds()
        except ProviderThrottleUnavailable as exc:
            raise HistoricalProviderThrottled(
                f"{operation} deferred: provider throttle state unavailable",
                retry_after=None, from_shared_gate=True, gate_unavailable=True) from exc
        if remaining is not None:
            raise HistoricalProviderThrottled(
                f"{operation} deferred: provider throttle active", retry_after=remaining, from_shared_gate=True)

    def _record_throttle(self, operation: str, status_code: int, retry_after_header: str | None, attempt: int) -> None:
        """Honor the provider's FULL wait durably, then defer - never an in-process capped retry."""
        seconds = None
        if retry_after_header:
            try:
                seconds = max(0.0, float(retry_after_header))
            except ValueError:
                try:   # HTTP-date form (RFC 9110): absolute, so no local-clock ambiguity
                    from email.utils import parsedate_to_datetime
                    parsed = parsedate_to_datetime(retry_after_header.strip())
                    if parsed is not None:
                        if parsed.tzinfo is None:
                            parsed = parsed.replace(tzinfo=timezone.utc)
                        seconds = max(0.0, (parsed - datetime.now(timezone.utc)).total_seconds())
                except (TypeError, ValueError, OverflowError):
                    seconds = None
        if seconds is None:
            seconds = self._retry_delay(attempt)   # same value the old path would have slept; never shorter
        try:
            _throttle_store().record_wait(seconds, f"HTTP {status_code}")
        except Exception as exc:   # a store failure must not mask the provider's wait
            logger.error("provider throttle record failed: %s", type(exc).__name__)
        raise HistoricalProviderThrottled(
            f"{operation} throttled by provider (HTTP {status_code})", retry_after=seconds)

    @staticmethod
    def _retry_delay(attempt: int, retry_after: str | None = None) -> float:
        if retry_after:
            try:
                return min(30.0, max(0.0, float(retry_after)))
            except ValueError as _exc:
                _log_swallowed(logger, "binance_client:86", _exc, level=logging.DEBUG)
        return min(30.0, (0.5 * (2**attempt)) + random.uniform(0.0, 0.25))

    @classmethod
    def _get_with_deadline(cls, url, **kwargs):
        # Module-level requests.get, not a fresh Session per call: a new
        # Session bought no connection reuse, and it bypassed the offline
        # transport boundary the tests mock, leaking real Binance calls
        # (HTTP 451 on CI runners) from supposedly offline tests (CG-A07).
        for _ in range(31):
            cls._audit_deadline_check()
            response = requests.get(url, allow_redirects=False, **kwargs)
            if getattr(response, "status_code", 200) not in (301, 302, 303, 307, 308):
                return response
            location = (getattr(response, "headers", {}) or {}).get("Location")
            if not location:
                return response
            from urllib.parse import urljoin
            url = urljoin(url, location)
            kwargs.pop("params", None)
        return response

    @staticmethod
    def _audit_deadline_check() -> None:
        from capitalguard.application.services.historical_ai_shadow import AUDIT_DEADLINE
        deadline = AUDIT_DEADLINE.get()
        if deadline is not None and datetime.now(timezone.utc) >= deadline:
            raise TimeoutError("audit deadline")

    def _stream_vision_agg_day(self, *, symbol: str, day, market: str):
        """Yield (trade_id, price, timestamp_ms) for one archive day.

        Raises VisionArchiveAbsent only on a checked HTTP 404 for
        that day, VisionArchiveUnavailable on transport / non-404
        status / malformed archive -- absence is never inferred
        from a failure to read.
        """
        normalized_market = market.upper()
        market_path = "um" if normalized_market == "FUTURES" else "spot"
        day_iso = day.isoformat()
        if normalized_market == "FUTURES":
            url = f"https://data.binance.vision/data/futures/{market_path}/daily/aggTrades/{symbol}/{symbol}-aggTrades-{day_iso}.zip"
        else:
            url = f"https://data.binance.vision/data/spot/daily/aggTrades/{symbol}/{symbol}-aggTrades-{day_iso}.zip"
        self._audit_deadline_check()
        try:
            response = self._get_with_deadline(url, timeout=30)
        except requests.RequestException as exc:
            raise VisionArchiveUnavailable(
                f"vision_archive_transport:{type(exc).__name__}") from exc
        if response.status_code == 404:
            raise VisionArchiveAbsent(
                f"vision_archive_day_absent:{day_iso}")
        if response.status_code != 200:
            raise VisionArchiveUnavailable(
                f"vision_archive_http_{response.status_code}:{day_iso}")
        try:
            with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
                members = [name for name in archive.namelist() if name.lower().endswith((".csv", ".csv.gz"))]
                if not members:
                    raise VisionArchiveUnavailable(
                        f"vision_archive_no_csv:{day_iso}")
                raw = archive.open(members[0])
                stream = gzip.open(raw, mode="rt", newline="") if members[0].lower().endswith(".gz") else io.TextIOWrapper(raw)
                try:
                    reader = csv.reader(stream)
                    for row in reader:
                        if len(row) < 6 or not row[0] or row[0].lower().startswith("agg"):
                            continue
                        try:
                            timestamp_ms = int(row[5])
                            trade_id = int(row[0])
                            price = self._positive_decimal(row[1])
                        except (ValueError, TypeError, OverflowError) as _exc:
                            _log_swallowed(logger, "binance_client:vision_row", _exc, level=logging.DEBUG)
                            continue
                        yield trade_id, price, timestamp_ms
                finally:
                    stream.close()
        except (zipfile.BadZipFile, OSError) as exc:
            raise VisionArchiveUnavailable(
                f"vision_archive_malformed:{type(exc).__name__}") from exc

    def _fetch_vision_agg_trades(self, *, symbol: str, start: datetime, end: datetime, market: str) -> list[dict]:
        """Stream one archive day and retain only the disputed minute."""
        normalized_market = market.upper()
        if normalized_market not in {"SPOT", "FUTURES"}:
            return []
        day = start.astimezone(timezone.utc).date()
        start_ms = int(start.timestamp() * 1000)
        end_ms = int(end.timestamp() * 1000)
        rows: list[dict] = []
        try:
            for trade_id, price, timestamp_ms in self._stream_vision_agg_day(
                    symbol=symbol, day=day, market=normalized_market):
                if timestamp_ms < start_ms:
                    continue
                if timestamp_ms > end_ms:
                    break
                rows.append({
                    "timestamp": datetime.fromtimestamp(
                        timestamp_ms / 1000, tz=timezone.utc),
                    "price": price, "trade_id": trade_id})
        except (VisionArchiveAbsent, VisionArchiveUnavailable):
            return []
        return rows

    def fetch_vision_agg_trades_bracketed(self, *, symbol: str,
                                          start_ms: int,
                                          end_ms_exclusive: int,
                                          market: str) -> list[dict]:
        """Checked archive capture of one window plus its bracket.

        Returns the interior prints of [start_ms, end_ms_exclusive)
        with the single predecessor print before the window and
        the single successor print at/after its end (searching
        neighbouring archive days when the bracket lies across
        midnight), so callers can prove id continuity exactly as
        with live evidence.  A required in-window archive day
        checked absent raises VisionArchiveAbsent; transport or
        malformed reads raise VisionArchiveUnavailable.  A bracket
        that cannot be found within a bounded neighbouring-day
        search is simply omitted -- verification then holds the
        window named instead of assuming continuity.
        """
        from datetime import timedelta
        normalized_market = market.upper()
        if normalized_market not in {"SPOT", "FUTURES"}:
            raise VisionArchiveUnavailable("vision_archive_market")
        if end_ms_exclusive <= start_ms:
            raise VisionArchiveUnavailable("vision_archive_empty_window")
        start_day = datetime.fromtimestamp(
            start_ms / 1000, tz=timezone.utc).date()
        last_day = datetime.fromtimestamp(
            (end_ms_exclusive - 1) / 1000, tz=timezone.utc).date()
        predecessor = None
        interior: list[dict] = []
        successor = None
        day = start_day
        while day <= last_day:
            for trade_id, price, timestamp_ms in \
                    self._stream_vision_agg_day(
                        symbol=symbol, day=day,
                        market=normalized_market):
                row = {
                    "timestamp": datetime.fromtimestamp(
                        timestamp_ms / 1000, tz=timezone.utc),
                    "price": price, "trade_id": trade_id}
                if timestamp_ms < start_ms:
                    predecessor = row
                elif timestamp_ms < end_ms_exclusive:
                    interior.append(row)
                    if len(interior) > 200_000:
                        raise VisionArchiveUnavailable(
                            "vision_archive_window_too_large")
                else:
                    successor = row
                    break
            if successor is not None:
                break
            day += timedelta(days=1)
        # Bracket across midnight / illiquid edges: bounded search
        # of neighbouring days.  Absence there is not proof about
        # the window itself, so it only ends the search.
        search_day = start_day - timedelta(days=1)
        for _ in range(7):
            if predecessor is not None:
                break
            try:
                for trade_id, price, timestamp_ms in \
                        self._stream_vision_agg_day(
                            symbol=symbol, day=search_day,
                            market=normalized_market):
                    if timestamp_ms < start_ms:
                        predecessor = {
                            "timestamp": datetime.fromtimestamp(
                                timestamp_ms / 1000, tz=timezone.utc),
                            "price": price, "trade_id": trade_id}
            except VisionArchiveAbsent:
                break
            search_day -= timedelta(days=1)
        search_day = last_day + timedelta(days=1)
        for _ in range(7):
            if successor is not None:
                break
            try:
                for trade_id, price, timestamp_ms in \
                        self._stream_vision_agg_day(
                            symbol=symbol, day=search_day,
                            market=normalized_market):
                    if timestamp_ms >= end_ms_exclusive:
                        successor = {
                            "timestamp": datetime.fromtimestamp(
                                timestamp_ms / 1000, tz=timezone.utc),
                            "price": price, "trade_id": trade_id}
                        break
            except VisionArchiveAbsent:
                break
            search_day += timedelta(days=1)
        rows = ([predecessor] if predecessor else []) + interior \
            + ([successor] if successor else [])
        return sorted(rows, key=lambda r: r["trade_id"])

    def fetch_agg_trades(self, *, symbol: str, start: datetime, end: datetime, market: str = "SPOT", limit: int = 1000, timeout_seconds: float = 10.0, max_retries: int = 3) -> list[dict]:
        """Fetch aggregate trades for one disputed candle; replay policy remains outside the client."""
        normalized_symbol = symbol.strip().upper()
        if not SYMBOL_PATTERN.fullmatch(normalized_symbol):
            raise HistoricalMarketProviderError("Aggregate trade symbol is invalid")
        if start.tzinfo is None or end.tzinfo is None:
            raise HistoricalMarketProviderError("Aggregate trade bounds must be timezone-aware")
        start_utc, end_utc = start.astimezone(timezone.utc), end.astimezone(timezone.utc)
        if start_utc >= end_utc or (end_utc - start_utc).total_seconds() > 60.001:
            raise HistoricalMarketProviderError("Aggregate trade window must be within one minute")
        if not 1 <= limit <= 1000:
            raise HistoricalMarketProviderError("Aggregate trade limit is out of range")
        normalized_market = market.strip().upper()
        if normalized_market not in {"SPOT", "FUTURES"}:
            raise HistoricalMarketProviderError("Aggregate trade market is unsupported")
        endpoint = FUTURES_AGG_TRADES if normalized_market == "FUTURES" else SPOT_AGG_TRADES
        params = {"symbol": normalized_symbol, "startTime": int(start_utc.timestamp() * 1000), "endTime": int(end_utc.timestamp() * 1000), "limit": limit}
        rows = None
        for attempt in range(max_retries + 1):
            # Another worker may have persisted a wait while this call backed off.
            self._gate_check("aggregate trades")
            self._audit_deadline_check()
            # Every attempt is a real aggTrades REST call, so every
            # attempt draws from the ONE budget of its venue, shared
            # with WS backfill paging and the timed Spot price
            # (reviewer HOLD 2026-12-29, cause 2). The vision archive
            # fallback below is a different host with no request-weight
            # accounting and does not draw from it.
            aggtrades_budget(normalized_market).acquire_sync()
            self._audit_deadline_check()
            try:
                response = self._get_with_deadline(endpoint, params=params, timeout=timeout_seconds)
                if response.status_code in THROTTLE_STATUS_CODES:
                    self._record_throttle("aggregate trades", response.status_code, (response.headers or {}).get("Retry-After"), attempt)
                if response.status_code == 404:
                    return sorted(self._fetch_vision_agg_trades(symbol=normalized_symbol, start=start_utc, end=end_utc, market=normalized_market), key=lambda x: (x["timestamp"], x.get("trade_id") or 0))
                if response.status_code in RETRYABLE_STATUS_CODES:
                    if attempt >= max_retries:
                        response.raise_for_status()
                    time.sleep(self._retry_delay(attempt, (response.headers or {}).get("Retry-After")))
                    continue
                response.raise_for_status()
                rows = response.json()
                break
            except requests.RequestException:
                if attempt >= max_retries:
                    break
                time.sleep(self._retry_delay(attempt))
            except ValueError as exc:
                raise HistoricalMarketProviderError("Aggregate trade provider returned invalid JSON") from exc
        if isinstance(rows, list) and len(rows) <= limit:
            trades = []
            for row in rows:
                if not isinstance(row, dict) or "p" not in row or "T" not in row:
                    raise HistoricalMarketProviderError("Aggregate trade payload is malformed")
                try:
                    timestamp = datetime.fromtimestamp(int(row["T"]) / 1000, tz=timezone.utc)
                    price = self._positive_decimal(row["p"])
                except (TypeError, ValueError, OverflowError) as exc:
                    raise HistoricalMarketProviderError("Aggregate trade payload contains invalid values") from exc
                if start_utc <= timestamp <= end_utc:
                    trades.append({"timestamp": timestamp, "price": price, "trade_id": row.get("a")})
            if trades:
                return sorted(trades, key=lambda x: (x["timestamp"], x.get("trade_id") or 0))
        return sorted([t for t in self._fetch_vision_agg_trades(symbol=normalized_symbol, start=start_utc, end=end_utc, market=normalized_market)], key=lambda x: (x["timestamp"], x.get("trade_id") or 0))

    def get_historical_ohlcv(self, *, symbol: str, interval: str, start: datetime, end: datetime, market: str = "SPOT", limit: int = MAX_KLINES_LIMIT, timeout_seconds: float = 10.0, max_retries: int = 4) -> list[BinanceHistoricalCandle]:
        normalized_symbol, normalized_interval, start_utc, end_utc = self._validate_historical_request(symbol, interval, start, end, limit)
        normalized_market = market.strip().upper()
        if normalized_market not in {"SPOT", "FUTURES"}:
            raise HistoricalMarketProviderError("Historical candle market is unsupported")
        if not 0.1 <= timeout_seconds <= 30:
            raise HistoricalMarketProviderError("Historical candle timeout is out of range")
        if not 0 <= max_retries <= 8:
            raise HistoricalMarketProviderError("Historical candle max_retries is out of range")
        endpoint = FUTURES_KLINES if normalized_market == "FUTURES" else SPOT_KLINES
        params = {"symbol": normalized_symbol, "interval": normalized_interval, "startTime": int(start_utc.timestamp() * 1000), "endTime": int(end_utc.timestamp() * 1000), "limit": limit}
        response = None
        rows = None
        for attempt in range(max_retries + 1):
            # Another worker may have persisted a wait while this call backed off.
            self._gate_check("historical OHLCV")
            if self._before_ohlcv_send is not None:
                self._before_ohlcv_send()
            try:
                response = self._get_with_deadline(endpoint, params=params, timeout=timeout_seconds)
                status_code = getattr(response, "status_code", 200)
                if status_code in THROTTLE_STATUS_CODES:
                    self._record_throttle("historical OHLCV", status_code, (getattr(response, "headers", {}) or {}).get("Retry-After"), attempt)
                if status_code in RETRYABLE_STATUS_CODES:
                    if attempt >= max_retries:
                        response.raise_for_status()
                    headers = getattr(response, "headers", {}) or {}
                    time.sleep(self._retry_delay(attempt, headers.get("Retry-After")))
                    continue
                try:
                    response.raise_for_status()
                except requests.HTTPError:
                    logger.error(
                        "Binance historical OHLCV HTTP error: status=%s symbol=%s interval=%s market=%s "
                        "start_ms=%s end_ms=%s",
                        response.status_code, normalized_symbol, normalized_interval, normalized_market,
                        params.get("startTime"), params.get("endTime"),
                    )
                    raise
                rows = response.json()
                break
            except requests.RequestException as exc:
                status = getattr(response, "status_code", None)
                logger.error(
                    "Binance historical OHLCV request failed: status=%s symbol=%s interval=%s market=%s "
                    "start_ms=%s end_ms=%s err_type=%s",
                    status, normalized_symbol, normalized_interval, normalized_market, params.get("startTime"),
                    params.get("endTime"), type(exc).__name__,
                )
                if attempt >= max_retries:
                    if status is not None:
                        code = _extract_binance_error_code(response)
                        detail = f"HTTP {status}" + (f" code {code}" if code is not None else "")
                    else:
                        detail = f"error type {type(exc).__name__}"
                    raise HistoricalMarketProviderError(
                        f"Historical candle provider is unavailable ({detail})"
                    ) from exc
                delay = self._retry_delay(attempt)
                # A caller with a finite round may defer a transport-only retry that cannot
                # fit. Provider cooldown/Retry-After handling above is unchanged.
                if self._before_ohlcv_transport_retry is not None and isinstance(
                    exc, (requests.Timeout, requests.ConnectionError)
                ):
                    self._before_ohlcv_transport_retry(delay)
                time.sleep(delay)
            except ValueError as exc:
                raise HistoricalMarketProviderError("Historical candle provider returned invalid JSON") from exc
        if response is None or rows is None:
            raise HistoricalMarketProviderError("Historical candle provider is unavailable")
        if not isinstance(rows, list) or len(rows) > limit:
            raise HistoricalMarketProviderError("Historical candle provider returned invalid payload")
        candles: list[BinanceHistoricalCandle] = []
        seen: set[datetime] = set()
        for row in rows:
            if not isinstance(row, list) or len(row) < 6:
                raise HistoricalMarketProviderError("Historical candle provider returned malformed candle")
            try:
                open_time = datetime.fromtimestamp(int(row[0]) / 1000, tz=timezone.utc)
            except (TypeError, ValueError, OverflowError) as exc:
                raise HistoricalMarketProviderError("Historical candle timestamp is invalid") from exc
            if not start_utc <= open_time <= end_utc or open_time in seen:
                raise HistoricalMarketProviderError("Historical candle range is inconsistent")
            seen.add(open_time)
            close_time_ms = row[6] if len(row) > 6 and type(row[6]) is int and row[6] >= int(row[0]) else None
            candles.append(BinanceHistoricalCandle(symbol=normalized_symbol, market=normalized_market, interval=normalized_interval, open_time=open_time, open=self._positive_decimal(row[1]), high=self._positive_decimal(row[2]), low=self._positive_decimal(row[3]), close=self._positive_decimal(row[4]), volume=self._non_negative_decimal(row[5]), provider_endpoint=endpoint, close_time_ms=close_time_ms))
        return sorted(candles, key=lambda candle: candle.open_time)
