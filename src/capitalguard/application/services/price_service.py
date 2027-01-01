#--- START OF FULL, FINAL, AND CONFIRMED READY-TO-USE FILE: src/capitalguard/application/services/price_service.py ---
# File: src/capitalguard/application/services/price_service.py
# Version: v17.0.0-WS-FIRST
#
# ✅ THE FIX — توحيد مصدر الأسعار (WebSocket أولاً):
#
# المشكلة التي كانت في v16:
#   price_service كان يقرأ من InMemoryCache منفصل بمفاتيح مختلفة تماماً:
#     "price:any:futures:BTCUSDT"  ← دائماً فارغ
#   فيقفز مباشرة لـ Binance REST → 429 Too Many Requests
#   بينما PriceStreamer (WebSocket) يكتب في core_cache:
#     "price:FUTURES:BTCUSDT" → 71000.0  ← لم يقرأه أحد!
#
# Pipeline الجديد — 4 مراحل بالترتيب:
#
#   L0: InMemoryCache (price_cache)
#       sync، بدون event loop، أسرع ما يكون
#       Venue and aggregate entries use separate keys and a 10s TTL.
#
#   L1: core_cache (WebSocket)
#       يقرأ مفاتيح "price:FUTURES:{symbol}" / "price:SPOT:{symbol}"
#       نفس المفاتيح التي يكتبها PriceStreamer → صفر REST calls
#       في حالات الاستخدام الاعتيادية
#
#   L2: Binance REST (async - httpx)
#       فقط إذا WS لم يُغذِّ الكاش بعد (رمز جديد أو startup)
#       أو عند force_refresh=True (أوامر MARKET)
#
#   L3: CoinGecko
#       fallback نهائي عند حجب Binance REST (429/451)
#
# ✅ محفوظ من الأصل:
#   - price_cache (InMemoryCache) كـ module-level instance
#   - import asyncio
#   - get_preview_price() alias
#   - _normalize_symbol()
#   - force_refresh parameter
#
# Reviewed-by: Guardian Protocol v1 — 2026-03-15

from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

from capitalguard.infrastructure.cache import InMemoryCache
from capitalguard.infrastructure.market.card_quotes import CardObservedQuote
from capitalguard.infrastructure.market.market_venue import SPOT, venue_for_market
from capitalguard.infrastructure.pricing.binance import BinancePricing, SpotReceiptQuote
from capitalguard.infrastructure.pricing.coingecko_client import CoinGeckoClient
from capitalguard.infrastructure.observability.swallow import log_swallowed as _log_swallowed

log = logging.getLogger(__name__)

# ✅ محفوظ: L0 cache — sync، بلا event loop، thread-safe
# يُقلِّل الضغط على core_cache وREST calls
price_cache = InMemoryCache(ttl_seconds=10)


@dataclass
class PriceService:
    """
    خدمة الأسعار الموحَّدة — Pipeline رباعي المراحل.

    L0: InMemoryCache  → sync، أسرع مصدر
    L1: WebSocket/core_cache → يقرأ ما كتبه PriceStreamer
    L2: Binance REST   → fallback عند غياب WS
    L3: CoinGecko      → fallback نهائي
    """

    # ─────────────────────────────────────────────────────────────
    # Internal helpers
    # ─────────────────────────────────────────────────────────────

    def _normalize_symbol(self, symbol: str) -> str:
        """يُطبِّع الرمز إلى صيغة زوج التداول الكاملة (BTC → BTCUSDT)."""
        symbol_upper = (symbol or "").strip().upper()
        # A bare BTC/ETH is a base asset, not a pair: the substring test below
        # would return it unchanged and the lookup would query an invalid pair.
        if symbol_upper in ("BTC", "ETH"):
            return f"{symbol_upper}USDT"
        # F-52: a quote asset only counts as a pair when it is the suffix.
        # The old substring test left short symbols that merely contain a quote
        # token (e.g. leveraged tokens like BTCUP) unchanged, so the lookup
        # queried an invalid pair.
        if any(symbol_upper.endswith(pair) for pair in
               ("USDT", "PERP", "BTC", "ETH", "BUSD", "USDC")):
            return symbol_upper
        if 2 <= len(symbol_upper) <= 5 and symbol_upper.isalpha():
            normalized = f"{symbol_upper}USDT"
            log.debug("Normalizing symbol '%s' to '%s'", symbol, normalized)
            return normalized
        return symbol_upper

    def _l0_key(self, symbol: str, market: str) -> str:
        """مفتاح L0 (InMemoryCache) — محلي لهذه الخدمة."""
        return f"price:venue:{market.lower()}:{symbol}"

    async def _get_from_ws_cache(
        self, symbol: str, market: str
    ) -> Optional[float]:
        """
        L1: يقرأ من core_cache بنفس مفاتيح PriceStreamer:
          "price:FUTURES:{symbol}"  أو  "price:SPOT:{symbol}"
        """
        try:
            from capitalguard.infrastructure.price_cache import core_cache

            market_upper = (market or "Futures").upper()
            # Single-venue read: a venue's price key is only ever served for
            # that venue. No cross-market fallback — Spot and Futures prices
            # are different instruments, not substitutes.
            venue_key = (
                f"price:SPOT:{symbol}"
                if "SPOT" in market_upper
                else f"price:FUTURES:{symbol}"
            )
            price = await core_cache.get(venue_key)
            if price is not None:
                return float(price)

        except Exception as e:
            log.debug("WS cache lookup failed for %s (%s)", symbol, type(e).__name__)
        return None

    async def _write_back_cache(self, symbol: str, market: str, price: float) -> None:
        """Store Binance REST only in the same-venue L0 and L1 keys."""
        try:
            price_cache.set(self._l0_key(symbol, market), price, ttl_seconds=10)
        except Exception as _exc:
            _log_swallowed(log, "price_service:write_back_venue_l0", _exc, level=logging.WARNING)

        # L1 — async، قد يفشل في بعض الـ loop contexts
        try:
            from capitalguard.infrastructure.price_cache import core_cache
            market_upper = (market or "Futures").upper()
            ws_key = (
                f"price:SPOT:{symbol}"
                if "SPOT" in market_upper
                else f"price:FUTURES:{symbol}"
            )
            await core_cache.set(ws_key, price, ttl=10)
        except Exception as _exc:
            _log_swallowed(log, "price_service:145", _exc, level=logging.WARNING)

    # ─────────────────────────────────────────────────────────────
    # Public API
    # ─────────────────────────────────────────────────────────────

    async def _get_timed_quote(self, symbol: str, market: str, fetch, *,
                               cached_only: bool = False) -> Optional[CardObservedQuote]:
        """One timed-quote read whose cache dies with the venue timestamp.

        The cache TTL is the quote's remaining documented life
        (CARD_QUOTE_MAX_AGE from its venue observed_at), never 10s from
        fetch time: anchoring to fetch kept serving an already-expired
        print, and every retry inside that window refused instead of
        re-fetching. A transient fetch failure is negative-cached only
        briefly (bounded retry), not for the whole freshness window.
        Callers still gate age on the original timestamp themselves.
        """
        from capitalguard.infrastructure.market.card_quotes import CARD_QUOTE_MAX_AGE

        if os.getenv("MARKET_DATA_PROVIDER", "binance").lower() != "binance":
            return None
        normalized = self._normalize_symbol(symbol)
        key = f"price:venue-observed:{market}:{normalized}"
        cached = price_cache.get(key)
        if cached is not None:
            if isinstance(cached, CardObservedQuote):
                age = (datetime.now(timezone.utc) - cached.observed_at).total_seconds()
                if 0 <= age < CARD_QUOTE_MAX_AGE:
                    return cached
                price_cache.delete(key)  # expired print: re-fetch, never re-serve
            else:
                return None  # brief negative cache still bounding retries
        if cached_only:
            return None
        quote = await fetch(normalized)
        if quote is None:
            price_cache.set(key, False, ttl_seconds=1)
        else:
            remaining = CARD_QUOTE_MAX_AGE - (
                datetime.now(timezone.utc) - quote.observed_at).total_seconds()
            if remaining > 0:
                price_cache.set(key, quote, ttl_seconds=remaining)
            else:
                # Already-expired print: bound re-fetching the same stale
                # print (a quiet symbol's last trade) like a failure.
                price_cache.set(key, False, ttl_seconds=1)
        return quote

    async def get_timed_futures_quote(self, symbol: str, *, cached_only: bool = False) -> Optional[CardObservedQuote]:
        """Opt-in only. Bound sequential REST calls without renewing the venue timestamp.

        This is not a shared single-flight claim and does not update the scalar cache used by Core.
        The browser-facing reader independently checks the original timestamp on every response.
        """
        return await self._get_timed_quote(
            symbol, "futures", BinancePricing.get_timed_futures_price,
            cached_only=cached_only)

    async def get_timed_spot_quote(self, symbol: str, *, cached_only: bool = False) -> Optional[CardObservedQuote]:
        return await self._get_timed_quote(
            symbol, "spot", BinancePricing.get_timed_spot_price,
            cached_only=cached_only)

    async def get_spot_display_quote(self, symbol: str) -> Optional[SpotReceiptQuote]:
        if os.getenv("MARKET_DATA_PROVIDER", "binance").lower() != "binance":
            return None
        normalized = self._normalize_symbol(symbol)
        key = f"price:spot-display-receipt:{normalized}"
        cached = price_cache.get(key)
        if cached is not None:
            return cached if isinstance(cached, SpotReceiptQuote) else None
        quote = await BinancePricing.get_spot_display_price(normalized)
        price_cache.set(key, quote if quote is not None else False, ttl_seconds=10)
        return quote

    async def get_cached_price(
        self,
        symbol: str,
        market: str,
        force_refresh: bool = False,
        allow_coingecko: bool = True,
    ) -> Optional[float]:
        """
        يُعيد سعر الرمز عبر pipeline رباعي المراحل.

        force_refresh=True:
          يتخطى L0 وL1 ويجلب مباشرة من L2/L3.
          يُستخدم لأوامر MARKET التي تحتاج السعر اللحظي الدقيق.

        allow_coingecko=False:
          fail-closed for execution paths — a CoinGecko aggregate price is a
          display source, never a trusted execution price. Callers filling a
          real close/partial must pass False; None means "no trusted price".
        """
        if not symbol:
            return None

        # Select one venue before either cache lookup or the provider request.
        # The live index's existing NULL-market policy is Futures; unknown
        # venues are not eligible to query or populate either market's cache.
        market = venue_for_market(market)
        if market is None:
            return None
        normalized = self._normalize_symbol(symbol)

        # ── L0: InMemoryCache (sync — بلا event loop) ─────────────
        if not force_refresh:
            try:
                cached = price_cache.get(self._l0_key(normalized, market))
                if cached is not None:
                    return cached
            except Exception as _exc:
                _log_swallowed(log, "price_service:176", _exc, level=logging.WARNING)

        # ── L1: WebSocket core_cache ───────────────────────────────
        if not force_refresh:
            ws_price = await self._get_from_ws_cache(normalized, market)
            if ws_price is not None:
                log.debug(
                    "Price for %s from WebSocket cache: %s",
                    normalized, ws_price,
                )
                # كتابة في L0 للمرات القادمة
                try:
                    price_cache.set(
                        self._l0_key(normalized, market),
                        ws_price,
                        ttl_seconds=10,
                    )
                except Exception as _exc:
                    _log_swallowed(log, "price_service:194", _exc, level=logging.WARNING)
                return ws_price

        # ── L2: Binance REST ────────────────────────────────────────
        provider_env = os.getenv("MARKET_DATA_PROVIDER", "binance").lower()
        live_price: Optional[float] = None
        miss_key = f"price:venue-rest-miss:{market.lower()}:{normalized}"
        venue_rest_missed = False
        if not force_refresh and provider_env == "binance":
            try:
                venue_rest_missed = price_cache.get(miss_key) is True
            except Exception as _exc:
                _log_swallowed(log, "price_service:read_venue_rest_miss", _exc, level=logging.WARNING)

        if provider_env == "binance" and not venue_rest_missed:
            try:
                is_spot = market == SPOT
                # ✅ async مباشرة — BinancePricing.get_price أصبحت async
                live_price = await BinancePricing.get_price(normalized, is_spot)
            except Exception as e:
                log.warning("Binance REST failed for %s (%s)", normalized, type(e).__name__)
                live_price = None

            if live_price is None and (not force_refresh or allow_coingecko):
                # Repeated non-forced reads keep the old 10s fallback budget,
                # without feeding an aggregate value into a venue key. L1 above
                # can still return a venue quote immediately during that window.
                try:
                    price_cache.set(miss_key, True, ttl_seconds=10)
                except Exception as _exc:
                    _log_swallowed(log, "price_service:write_venue_rest_miss", _exc, level=logging.WARNING)

        if live_price is not None:
            await self._write_back_cache(normalized, market, live_price)
            return live_price

        # Aggregate fallback is only reachable by callers that permit it, and
        # neither its key nor its writes claim a venue. Venue is tried first.
        if allow_coingecko:
            aggregate_key = f"price:aggregate:coingecko:{normalized}"
            if not force_refresh:
                try:
                    cached_aggregate = price_cache.get(aggregate_key)
                    if cached_aggregate is not None:
                        return cached_aggregate
                except Exception as _exc:
                    _log_swallowed(log, "price_service:read_aggregate_l0", _exc, level=logging.WARNING)
            try:
                cg_client = CoinGeckoClient()
                aggregate = await cg_client.get_price(normalized)
            except Exception as e:
                log.error("CoinGecko failed for %s (%s)", normalized, type(e).__name__)
            else:
                if aggregate is not None:
                    try:
                        price_cache.set(aggregate_key, aggregate, ttl_seconds=10)
                    except Exception as _exc:
                        _log_swallowed(log, "price_service:write_back_aggregate_l0", _exc, level=logging.WARNING)
                    log.info("CoinGecko price for %s (display-only): %s", normalized, aggregate)
                    return aggregate

        log.error("All price providers failed for %s", normalized)
        return None

    async def get_binance_live_price(self, symbol: str, market: str = "Futures") -> Optional[float]:
        """Binance REST price for the given market (Futures or Spot) only: no cache layer, no CoinGecko fallback, no write-back.
        Returns None on any failure. Used by the breakeven guard, where the price must come from the
        same venue the stop is evaluated against."""
        if not symbol:
            return None
        try:
            is_spot = str(market or "Futures").lower().startswith("spot")
            return await BinancePricing.get_price(self._normalize_symbol(symbol), is_spot)
        except Exception as exc:
            _log_swallowed(log, "price_service:binance_live", exc, level=logging.WARNING)
            return None

    async def get_market_price_quote(self, symbol: str, market: str, *,
                                     allow_aggregate: bool = False) -> Optional[dict]:
        """Stage 6 labelled market price for display: symbol + market +
        source + observed time, keyed by symbol AND market so a Spot price
        never stands in for Futures (or the reverse). An aggregate
        (CoinGecko) value is labelled aggregate with market=None — it never
        claims to be a Futures price — and is refused for Futures unless
        the caller explicitly allows a labelled aggregate."""
        from datetime import datetime, timezone
        venue = venue_for_market(market)
        if not symbol or venue is None:
            return None
        normalized = self._normalize_symbol(symbol)
        price = await self.get_cached_price(normalized, venue, allow_coingecko=False)
        # Read time is stamped after the fetch it labels, never before it.
        # observed_at is this read time (the price may come from a
        # cache up to 10s old), never a market tick time; displays
        # declare it as وقت القراءة.
        observed_at = datetime.now(timezone.utc).isoformat()
        if price is not None:
            return {"symbol": normalized, "market": str(venue).upper(), "price": price,
                    "source": "Binance", "observed_at": observed_at, "aggregate": False}
        if allow_aggregate:
            aggregate = await self.get_cached_price(normalized, venue, allow_coingecko=True)
            if aggregate is not None:
                return {"symbol": normalized, "market": None, "price": aggregate,
                        "source": "CoinGecko (تجميعي)", "observed_at": observed_at,
                        "aggregate": True}
        return None

    # backward-compatible alias
    async def get_preview_price(
        self, symbol: str, market: str, force_refresh: bool = False
    ) -> Optional[float]:
        return await self.get_cached_price(symbol, market, force_refresh)
#--- END OF FULL, FINAL, AND CONFIRMED READY-TO-USE FILE: src/capitalguard/application/services/price_service.py ---
