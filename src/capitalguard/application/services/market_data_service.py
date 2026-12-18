#--- START OF FINAL, HARDENED, AND PRODUCTION-READY FILE (Version 1.4.0) ---
# src/capitalguard/application/services/market_data_service.py
#
# ✅ THE FIX (v1.4.0 — Circuit Breaker with Auto Recovery):
#
#   v1.3.0 أضاف: {429, 451, 403} → CoinGecko fallback فوري.
#   v1.4.0 يُضيف: Circuit Breaker كامل مع إعادة المحاولة التلقائية.
#
#   المشكلة في v1.3.0:
#     عند 429 كان النظام يتحول لـ CoinGecko نهائياً طوال الجلسة.
#     binance_blocked = True لكن لا شيء يُعيد ضبطها.
#
#   الحل — Circuit Breaker:
#     OPEN:      429 → CoinGecko + timer (30 دقيقة)
#     HALF-OPEN: بعد 30 دقيقة → إعادة محاولة Binance
#     CLOSED:    نجاح → Binance يعود كمصدر رئيسي
#
#   الفرق عن تغيير provider:
#     provider = إعداد Configuration (لا يتغير أثناء التشغيل)
#     binance_blocked = حالة تشغيل Runtime (يتغير تلقائياً)
#
# Reviewed-by: Guardian Protocol v1 — 2026-03-16

import logging
import asyncio
import os
import time
from typing import Dict, Any, Set

import httpx
from capitalguard.infrastructure.market.symbol_catalog import MarketVenue
from capitalguard.infrastructure.pricing.coingecko_client import CoinGeckoClient

log = logging.getLogger(__name__)
# Railway starts the API under Uvicorn, whose default INFO handler is already configured.
catalog_log = logging.getLogger("uvicorn.error.capitalguard.market_catalog")

BINANCE_ENDPOINTS = {
    "Spot": "https://api.binance.com/api/v3/exchangeInfo",
    "Futures-USD-M": "https://fapi.binance.com/fapi/v1/exchangeInfo",
    "Futures-COIN-M": "https://dapi.binance.com/dapi/v1/exchangeInfo",
}

class RecommendationVenueSymbolRejected(ValueError):
    def __init__(self, *, unsupported: bool):
        self.code = 'UNSUPPORTED_VENUE_SYMBOL' if unsupported else 'VENUE_SYMBOL_CATALOG_UNAVAILABLE'
        super().__init__('الرمز غير مدعوم في المنصة والسوق المحددين. اختر زوجاً مدعوماً مثل BTCUSDT؛ لم تُحفظ توصية.' if unsupported else
                         'تعذّر التحقق من قائمة رموز السوق؛ لم تُحفظ توصية. أعد المحاولة لاحقاً.')


# Existing recommendation routes have exactly one venue. Future selection must pass the
# recommendation's own venue, never infer one from the symbol or ask another venue for it.
CURRENT_RECOMMENDATION_VENUE = MarketVenue.BINANCE.value
_BINANCE_CATALOG_MARKETS = {'Spot': 'SPOT', 'Futures-USD-M': 'FUTURES', 'Futures-COIN-M': 'FUTURES-COIN-M'}


def require_recommendation_venue_symbol(service, *, venue: str, asset: str, market: str) -> None:
    """One membership gate for preview and a new write, scoped to the chosen venue and market."""
    read = getattr(service, 'trading_symbol_status', None)
    result = read(venue=venue, symbol=asset, market=market) if callable(read) else None
    if result is not True:
        raise RecommendationVenueSymbolRejected(unsupported=result is False)


# 429 = Too Many Requests (Railway shared IP)
# 451 = Geo-Block
# 403 = Forbidden
BINANCE_BLOCKED_CODES = {418, 429, 451, 403}  # 418=IP Ban, 429=Rate Limit, 451=Geo-Block, 403=Forbidden


class MarketDataService:
    """
    Smart data provider with Circuit Breaker pattern.

    Circuit Breaker states:
      CLOSED    → Binance يعمل (binance_blocked=False)
      OPEN      → Binance محجوب، CoinGecko نشط (binance_blocked=True)
      HALF-OPEN → بعد cooldown، يُحاول Binance مجدداً

    لا يتغير self.provider أثناء التشغيل.
    التحكم الكامل عبر self.binance_blocked فقط.
    """

    def __init__(self):
        self._symbols_cache: Dict[str, Dict[str, Any]] = {}
        self._cache_populated = False
        self._venue_trading_symbols: dict[tuple[str, str], frozenset[str]] = {}
        self.provider = os.getenv("MARKET_DATA_PROVIDER", "binance").lower()

        # ── Circuit Breaker state ──────────────────────────────
        self.binance_blocked = False
        self.binance_retry_after = 0.0
        self.retry_delay_seconds = int(
            os.getenv("BINANCE_RETRY_DELAY", "1800")  # 30 دقيقة افتراضياً
        )

    # ─────────────────────────────────────────────────────────────
    # Binance fetchers
    # ─────────────────────────────────────────────────────────────

    async def _fetch_from_binance_endpoint(
        self, client: httpx.AsyncClient, market: str, url: str
    ) -> tuple[str, list]:
        """Fetches symbols from a single Binance endpoint."""
        try:
            response = await client.get(url, timeout=15.0)

            if response.status_code in BINANCE_BLOCKED_CODES:
                reason = {
                    429: "Too Many Requests (shared IP)",
                    451: "Geo-Block",
                    403: "Forbidden",
                }.get(response.status_code, str(response.status_code))
                log.warning(
                    f"Binance blocked for {market} "
                    f"(HTTP {response.status_code} — {reason}). "
                    f"Activating Circuit Breaker. "
                    f"Retrying in {self.retry_delay_seconds}s."
                )
                self.binance_blocked = True
                self.binance_retry_after = time.time() + self.retry_delay_seconds
                return market, []

            response.raise_for_status()
            data = response.json()
            return market, data.get("symbols", [])

        except httpx.HTTPStatusError as e:
            if e.response.status_code in BINANCE_BLOCKED_CODES:
                blocked_status = e.response.status_code
                log.warning(
                    f"Binance blocked for {market} "
                    f"(HTTP {blocked_status}). "
                    f"Activating Circuit Breaker."
                )
                self.binance_blocked = True
                self.binance_retry_after = time.time() + self.retry_delay_seconds
            else:
                failed_status = e.response.status_code
                log.error(
                    f"Failed to fetch symbols for {market}: "
                    f"{failed_status}"
                )
            return market, []

        except Exception as e:
            log.error(
                "Unexpected error fetching symbols for %s (%s)", market, type(e).__name__
            )
            return market, []

    async def _refresh_binance_cache(self):
        """Fetches and consolidates symbols from all Binance endpoints."""
        log.info("Attempting to refresh symbols cache from Binance...")
        unified_cache: Dict[str, Dict[str, Any]] = {}

        async with httpx.AsyncClient() as client:
            tasks = [
                self._fetch_from_binance_endpoint(client, market, url)
                for market, url in BINANCE_ENDPOINTS.items()
            ]
            results = await asyncio.gather(*tasks)

        # Keep exact-market exchange evidence apart from the legacy CoinGecko fallback.
        # An entirely failed endpoint must never look like a verified negative listing.
        observed: dict[tuple[str, str], frozenset[str]] = {}
        successful_fetches = 0
        for market, symbols_list in results:
            if not isinstance(symbols_list, list) or not symbols_list or not all(
                isinstance(row, dict) and isinstance(row.get('symbol'), str) and
                bool(row['symbol']) and isinstance(row.get('status'), str) for row in symbols_list
            ):
                catalog_log.warning("Venue symbol catalog unavailable: venue=%s endpoint=%s retained=%s",
                                    MarketVenue.BINANCE.value, market,
                                    (MarketVenue.BINANCE.value, _BINANCE_CATALOG_MARKETS[market]) in self._venue_trading_symbols)
                continue
            successful_fetches += 1
            trading = frozenset(row['symbol'].upper() for row in symbols_list if row['status'] == 'TRADING')
            observed[(MarketVenue.BINANCE.value, _BINANCE_CATALOG_MARKETS[market])] = trading
            catalog_log.info("Venue symbol catalog observed: venue=%s endpoint=%s listed=%d trading=%d",
                     MarketVenue.BINANCE.value, market, len(symbols_list), len(trading))
            for symbol in trading:
                unified_cache.setdefault(symbol, {"markets": set()})["markets"].add(market)

        # Per-market merge: a failed refresh neither erases last-observed membership nor
        # turns a market that has never been observed into an empty, authoritative catalog.
        self._venue_trading_symbols = {**self._venue_trading_symbols, **observed}

        if unified_cache:
            self._symbols_cache = unified_cache
            self._cache_populated = True
            log.info(
                f"Binance symbols cache: {len(self._symbols_cache)} symbols "
                f"from {successful_fetches} endpoint(s)."
            )
            if successful_fetches > 0:
                self.binance_blocked = False   # Circuit Breaker → CLOSED
        else:
            log.error(
                "Binance symbols cache empty — all endpoints failed or blocked."
            )
            self._cache_populated = False
            self.binance_blocked = True
            self.binance_retry_after = time.time() + self.retry_delay_seconds

    # ─────────────────────────────────────────────────────────────
    # CoinGecko fetcher
    # ─────────────────────────────────────────────────────────────

    async def _refresh_coingecko_cache(self):
        """Fetches and constructs a symbol list from CoinGecko."""
        log.info("Refreshing symbols cache from CoinGecko...")
        cg_client = CoinGeckoClient()
        symbols = await cg_client.get_all_symbols()
        self._symbols_cache = {
            s: {"markets": {"Spot", "Futures-USD-M"}} for s in symbols
        }
        self._cache_populated = bool(self._symbols_cache)
        if self._cache_populated:
            log.info(
                f"CoinGecko symbols cache: {len(self._symbols_cache)} symbols."
            )
        else:
            log.error("CoinGecko symbols cache is empty.")

    # ─────────────────────────────────────────────────────────────
    # Public API
    # ─────────────────────────────────────────────────────────────

    async def refresh_symbols_cache(self) -> None:
        """
        Entry point لتحديث الكاش.
        يفحص Circuit Breaker قبل محاولة Binance.
        """
        if self.provider != "binance":
            await self._refresh_coingecko_cache()
            return

        # ── Circuit Breaker check ──────────────────────────────
        if self.binance_blocked:
            current_time = time.time()

            if current_time < self.binance_retry_after:
                remaining = int(self.binance_retry_after - current_time)
                log.info(
                    f"Binance cooldown active — using CoinGecko. "
                    f"Retry in {remaining}s."
                )
                await self._refresh_coingecko_cache()
                return

            # Cooldown انتهى → HALF-OPEN
            log.info("Binance cooldown finished — retrying Binance.")
            self.binance_blocked = False

        # ── Try Binance ────────────────────────────────────────
        await self._refresh_binance_cache()

        # إذا فشل Binance مجدداً → CoinGecko
        if self.binance_blocked:
            log.warning(
                "Binance still blocked after retry. "
                f"Switching to CoinGecko. "
                f"Next retry in {self.retry_delay_seconds}s."
            )
            await self._refresh_coingecko_cache()

    async def _refresh_catalog_on_tick(self):
        """Healthy catalogs still need refresh to see listings and delistings."""
        if self.provider != MarketVenue.BINANCE.value:
            return
        if self.binance_blocked and time.time() < self.binance_retry_after:
            return  # Don't hit a provider or re-fetch the existing CoinGecko fallback during cooldown.
        await self.refresh_symbols_cache()  # existing circuit breaker, half-open transition and fallback

    async def _auto_refresh_loop(self) -> None:
        """Use the existing worker and cadence for catalog freshness and circuit recovery."""
        while True:
            await asyncio.sleep(max(1, self.retry_delay_seconds))
            try:
                await self._refresh_catalog_on_tick()
            except Exception as exc:
                log.error("Catalog auto-refresh failed (%s)", type(exc).__name__)

    def trading_symbol_status(self, *, venue: str, symbol: str, market: str) -> bool | None:
        """Only the requested venue+market can prove membership; None means never observed."""
        key = (venue.strip().lower(), market.strip().upper())
        catalog = self._venue_trading_symbols.get(key)
        if catalog is None:
            return None
        if key[0] == MarketVenue.BINANCE.value:
            from capitalguard.application.services.price_service import PriceService
            symbol = PriceService()._normalize_symbol(symbol)
        return symbol.strip().upper() in catalog

    def is_valid_symbol(self, symbol: str, market: str) -> bool:
        """
        Validates a symbol against the populated cache.
        يعتمد على binance_blocked لتحديد منطق التحقق:
          - binance_blocked=True  → CoinGecko cache → True لكل الرموز
          - binance_blocked=False → Binance cache   → يتحقق من market
        """
        if not self._cache_populated:
            log.warning(
                "Symbol cache is not populated. "
                "Validation may be unreliable, allowing symbol through."
            )
            return True

        symbol_upper = (symbol or "").strip().upper()

        if symbol_upper not in self._symbols_cache:
            return False

        # إذا كان الكاش من CoinGecko (أثناء الحجب) → True دائماً
        if self.binance_blocked:
            return True

        available_markets = self._symbols_cache[symbol_upper]["markets"]
        market_lower = (market or "").lower()
        for available_market in available_markets:
            if market_lower in available_market.lower():
                return True

        return False

# --- END OF FINAL, HARDENED, AND PRODUCTION-READY FILE (Version 1.4.0) ---
#--- END OF FULL, FINAL, AND CONFIRMED READY-TO-USE FILE: src/capitalguard/application/services/market_data_service.py ---
