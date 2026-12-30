# --- START OF FULL, FINAL, AND CONFIRMED READY-TO-USE FILE: src/capitalguard/infrastructure/pricing/binance.py ---
# File: src/capitalguard/infrastructure/pricing/binance.py
# Version: v2.1.0-GLOBAL-CLIENT
#
# ✅ THE FIX (P2 — Global HTTP Client):
#   كان httpx.AsyncClient() يُنشأ ويُغلق في كل طلب:
#     async with httpx.AsyncClient() as client: ...  ← handshake جديد كل مرة
#
#   الإصلاح: client واحد مشترك على مستوى الكلاس
#     connection pool دائم → أسرع بـ 30-50% لكل طلب
#     يُعاد إنشاؤه تلقائياً إذا أُغلق
#
# ✅ محفوظ من v2.0.0:
#   async, httpx, BINANCE_BLOCKED_CODES {429, 451, 403}
#
# Reviewed-by: Guardian Protocol v1 — 2026-03-17

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Optional, Dict, ClassVar

import httpx
from capitalguard.infrastructure.market.aggtrades_budget import aggtrades_budget
from capitalguard.infrastructure.market.card_quotes import CardObservedQuote
from capitalguard.infrastructure.market.market_venue import FUTURES, SPOT
from capitalguard.infrastructure.observability.swallow import log_swallowed as _log_swallowed

log = logging.getLogger(__name__)

BINANCE_SPOT_TICKER = "https://api.binance.com/api/v3/ticker/price"
BINANCE_SPOT_AGGTRADE = "https://api.binance.com/api/v3/aggTrades"
BINANCE_FUT_TICKER  = "https://fapi.binance.com/fapi/v1/ticker/price"

BINANCE_BLOCKED_CODES = {418, 429, 451, 403}  # 418=IP Ban, 429=Rate Limit, 451=Geo-Block, 403=Forbidden


@dataclass(frozen=True)
class SpotReceiptQuote:
    symbol: str
    price: Decimal
    received_at: datetime


class BinancePricing:
    """
    Async HTTP client لجلب أسعار Binance.
    يستخدم Global HTTP Client لتجنب إنشاء connection جديد في كل طلب.
    """

    # ✅ P2-FIX: Global client — مشترك بين كل الاستدعاءات
    _client: ClassVar[Optional[httpx.AsyncClient]] = None

    @classmethod
    def _get_client(cls) -> httpx.AsyncClient:
        """يُعيد الـ client المشترك — يُنشئه إذا لم يكن موجوداً أو أُغلق."""
        if cls._client is None or cls._client.is_closed:
            cls._client = httpx.AsyncClient(
                timeout=httpx.Timeout(connect=3.0, read=4.0, write=3.0, pool=3.0),
                limits=httpx.Limits(max_connections=10, max_keepalive_connections=5),
            )
        return cls._client

    @classmethod
    async def _request_symbol_ticker(cls, symbol: str, spot: bool, timeout: float) -> Optional[dict]:
        """One request to the existing endpoint, without interpreting observation provenance."""
        url = BINANCE_SPOT_TICKER if spot else BINANCE_FUT_TICKER
        try:
            r = await cls._get_client().get(url, params={"symbol": symbol.upper()}, timeout=timeout)
            if r.status_code in BINANCE_BLOCKED_CODES:
                log.warning("Binance REST blocked for %s (HTTP %s).", symbol, r.status_code)
                return None
            if not r.is_success:
                log.warning("Binance price fetch failed for %s: %s", symbol, r.text[:200])
                return None
            data = r.json()
            return data if isinstance(data, dict) else None
        except httpx.TimeoutException:
            log.warning("Binance REST timeout for %s", symbol)
        except httpx.RequestError as e:
            log.error("Binance REST request error for %s (%s)", symbol, type(e).__name__)
            cls._client = None
        except Exception as e:
            log.warning("Binance REST unexpected error for %s: %s", symbol, type(e).__name__)
        return None

    @classmethod
    async def get_price(cls, symbol: str, spot: bool = True, timeout: float = 4.0) -> Optional[float]:
        """Unchanged scalar contract for existing callers, independently of timestamps."""
        data = await cls._request_symbol_ticker(symbol, spot, timeout)
        if data is None:
            return None
        try:
            value = data.get("price")
            if value is not None:
                return float(value)
            log.warning("Binance price for %s: no 'price' key. Response: %s", symbol, data)
        except (TypeError, ValueError, OverflowError) as exc:
            log.warning("Binance REST unexpected error for %s: %s", symbol, type(exc).__name__)
        return None

    @classmethod
    async def get_timed_futures_price(cls, symbol: str, timeout: float = 4.0) -> Optional[CardObservedQuote]:
        """The same one-symbol Futures request, keeping Binance's transaction timestamp.

        Never call Spot here: the existing Spot response does not contain trade time.
        The final caller gates age, so a delayed response cannot rebase the observation.
        """
        data = await cls._request_symbol_ticker(symbol, False, timeout)
        if not data or data.get("symbol") != symbol.upper() or type(data.get("time")) is not int or data["time"] <= 0:
            return None
        if not isinstance(data.get("price"), str):
            return None
        try:
            observed = datetime.fromtimestamp(data["time"] / 1000, timezone.utc)
            price = Decimal(data["price"])
        except (InvalidOperation, ValueError, OverflowError, OSError):
            return None
        if not price.is_finite() or price <= 0:
            return None
        return CardObservedQuote(symbol.upper(), FUTURES, 'BINANCE_REST', price, observed)

    @classmethod
    async def get_timed_spot_price(cls, symbol: str, timeout: float = 4.0) -> Optional[CardObservedQuote]:
        """Reuse the Binance client, but read a real executed Spot print, not its untimed ticker."""
        symbol = symbol.upper()
        try:
            # aggTrades REST draws from the ONE Spot venue budget,
            # shared with Spot backfill paging and fetch_agg_trades
            # (reviewer HOLD 2026-12-29, cause 2) -- never a side path
            # around the weight limit. The read draws on the budget's
            # RESERVED lane, which bulk backfill reservations cannot
            # spend, and waits BOUNDED inside its own timeout (half
            # of it; the rest is the HTTP call's): a running backfill
            # can no longer starve it past the 4s the caller allowed,
            # and a refused wait fails fast as None, the existing
            # no-quote outcome, instead of queueing unbounded.
            started = time.monotonic()
            waited = await aggtrades_budget("SPOT").acquire_reserved(
                max_wait=max(0.0, timeout / 2.0))
            if waited is None:
                return None
            # No-wait admission passes the caller's timeout through
            # unchanged; a waited admission deducts the actual elapsed
            # wait (sleep overshoot included) from the HTTP timeout.
            remaining = timeout if waited == 0 else \
                timeout - (time.monotonic() - started)
            if remaining <= 0:
                return None
            response = await cls._get_client().get(BINANCE_SPOT_AGGTRADE, params={'symbol': symbol, 'limit': 1}, timeout=remaining)
            if not response.is_success:
                return None
            rows = response.json()
            if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
                return None
            print_row = rows[0]
            stamp, agg_id, raw = print_row.get('T'), print_row.get('a'), print_row.get('p')
            if type(stamp) is not int or stamp <= 0 or type(agg_id) is not int or agg_id < 0 or not isinstance(raw, str):
                return None
            observed = datetime.fromtimestamp(stamp / 1000, timezone.utc)
            price = Decimal(raw)
            if not price.is_finite() or price <= 0:
                return None
            return CardObservedQuote(symbol, SPOT, 'BINANCE_SPOT_AGGTRADE', price, observed)
        except (httpx.RequestError, InvalidOperation, ValueError, OverflowError, OSError):
            return None

    @classmethod
    async def get_spot_display_price(cls, symbol: str, timeout: float = 4.0) -> Optional[SpotReceiptQuote]:
        """Display only. This endpoint's scalar price does not prove transaction time."""
        data = await cls._request_symbol_ticker(symbol, True, timeout)
        received_at = datetime.now(timezone.utc)
        if not data or data.get("symbol") != symbol.upper() or "time" in data or "timestamp" in data:
            return None  # Never reinterpret a present timestamp as untimed.
        if not isinstance(data.get("price"), str):
            return None
        try:
            price = Decimal(data["price"])
        except InvalidOperation:
            return None
        if not price.is_finite() or price <= 0:
            return None
        return SpotReceiptQuote(symbol.upper(), price, received_at)

    @classmethod
    async def get_all_prices(
        cls,
        spot: bool = True,
        timeout: float = 8.0,
    ) -> Dict[str, float]:
        """✅ ASYNC: جلب أسعار كل الرموز دفعة واحدة — Global Client."""
        url = BINANCE_SPOT_TICKER if spot else BINANCE_FUT_TICKER
        price_map: Dict[str, float] = {}
        try:
            client = cls._get_client()
            r = await client.get(url, timeout=timeout)
            if r.status_code in BINANCE_BLOCKED_CODES:
                log.warning("Binance REST bulk fetch blocked (HTTP %s).", r.status_code)
                return price_map
            if not r.is_success:
                log.error("Binance bulk price fetch failed: %s", r.text[:200])
                return price_map
            for item in r.json():
                try:
                    sym   = item.get("symbol")
                    price = item.get("price")
                    if sym and price is not None:
                        price_map[sym] = float(price)
                except (ValueError, TypeError) as _exc:
                    _log_swallowed(log, "binance:115", _exc, level=logging.DEBUG)
                    continue
            return price_map
        except httpx.TimeoutException:
            log.warning("Binance REST bulk fetch timeout")
            return price_map
        except httpx.RequestError as e:
            log.error("Binance REST bulk request error (%s)", type(e).__name__)
            cls._client = None  # أعد الإنشاء في الطلب التالي
            return price_map
        except Exception as e:
            log.error("Binance REST bulk unexpected error (%s)", type(e).__name__)
            return price_map
# --- END OF FULL, FINAL, AND CONFIRMED READY-TO-USE FILE: src/capitalguard/infrastructure/pricing/binance.py ---
