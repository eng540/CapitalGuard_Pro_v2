"""Chart-levels plausibility for the lab review card (design v6 part 3b, reviewer 2026-12-01).

Catches GROSS errors only: a level outside [0.5x, 2.0x] of the post-time reference price, or an
impossible geometry among LABELED roles. A clean pass is NOT a verification — the card always
keeps the "غير مؤكدة" header and words the clean line "لا تعارض ظاهر مع السعر وقت المنشور".
Nothing here stages, replays or executes anything; it only annotates the lab review card.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

log = logging.getLogger(__name__)

# Gross-error band around the reference price (reviewer: catches gross errors only, never "verified").
BAND_LOW = Decimal("0.5")
BAND_HIGH = Decimal("2.0")
# Fresh posts only: same 180s bound the staging path uses for its venue-exact market snapshot.
FRESH_REFERENCE_MAX_AGE_SECONDS = 180
REFERENCE_MARKET = "Futures"  # same venue as the staging market snapshot; shown in the card's reason line

_STATUS_OK = "OK"
_STATUS_FLAGGED = "FLAGGED"
_STATUS_UNVERIFIABLE = "UNVERIFIABLE"
_STATUS_NO_ASSET = "NO_ASSET"

_QUOTE_SUFFIXES = ("USDT", "BUSD", "USDC", "USD", "PERP")


def normalize_chart_asset(asset: Any) -> Optional[str]:
    """asset text from the chart read → stored symbol form ("FET/USDT"→FETUSDT, "BTCUSDT.P"→BTCUSDT).
    Returns None when the text cannot be converted; the caller reports UNVERIFIABLE, never an error."""
    if not isinstance(asset, str):
        return None
    text = asset.strip().upper().lstrip("$").strip()
    if not text or not re.fullmatch(r"[A-Z0-9/\._\-]{2,25}", text):
        return None
    text = re.sub(r"\.(P|PERP)$", "", text)  # BTCUSDT.P → BTCUSDT
    if "/" in text:
        base, _, quote = text.partition("/")
        if not base or quote not in _QUOTE_SUFFIXES:
            return None
        text = base + quote
    text = text.replace("-", "").replace("_", "")
    if any(text.endswith(q) for q in ("USDT", "BUSD", "USDC")):
        return text
    if re.fullmatch(r"[A-Z]{2,10}", text):
        return f"{text}USDT"
    return None


def _level_price(level: Any) -> Optional[Decimal]:
    if not isinstance(level, dict):
        return None
    try:
        d = Decimal(str(level.get("price")))
    except (InvalidOperation, ValueError):
        return None
    return d if d.is_finite() and d > 0 else None


def geometry_check(levels: list) -> str:
    """LABELED roles only (reviewer): entry/stop/target must sit in a consistent order for at least one
    direction. Returns "ok" | "broken" | "not_checked" (roles missing → nothing to check)."""
    entry = stop = None
    targets: list[Decimal] = []
    for lvl in levels:
        if not isinstance(lvl, dict) or lvl.get("level_class") != "LABELED":
            continue
        price = _level_price(lvl)
        if price is None:
            continue
        role = lvl.get("role")
        if role == "entry" and entry is None:
            entry = price
        elif role == "stop_loss" and stop is None:
            stop = price
        elif role == "target":
            targets.append(price)
    if entry is None or stop is None or not targets:
        return "not_checked"
    long_ok = stop < entry and all(t > entry for t in targets)
    short_ok = stop > entry and all(t < entry for t in targets)
    return "ok" if (long_ok or short_ok) else "broken"


def band_check(levels: list, reference_price: Decimal) -> list[str]:
    """Prices outside [0.5x, 2.0x] of the reference. Returns the offending price strings (empty = clean)."""
    low = reference_price * BAND_LOW
    high = reference_price * BAND_HIGH
    out: list[str] = []
    for lvl in levels:
        price = _level_price(lvl)
        if price is not None and not (low <= price <= high):
            out.append(str(lvl.get("price")))
    return out


async def reference_price_at(
    asset_symbol: str,
    as_of: datetime,
    *,
    candle_store: Any = None,
    price_service: Any = None,
    now: Optional[datetime] = None,
) -> tuple[Optional[Decimal], Optional[str]]:
    """Two-step post-time reference (accepted design): stored candles covering the post time first, then —
    for fresh posts only (age ≤ 180s, the staging bound) — the venue-exact cached price. Returns
    (price, source_label) or (None, None) → the caller reports UNVERIFIABLE."""
    if as_of.tzinfo is None:
        as_of = as_of.replace(tzinfo=timezone.utc)
    if candle_store is not None:
        try:
            candles = candle_store.get(
                asset=asset_symbol,
                market=REFERENCE_MARKET.upper(),
                start=as_of - timedelta(minutes=15),
                end=as_of,
            )
            if candles:
                return candles[-1].close, f"candles:{REFERENCE_MARKET}"
        except Exception as exc:
            log.warning("chart reference candle lookup failed: error_type=%s", type(exc).__name__)
    now = now or datetime.now(timezone.utc)
    age_seconds = (now - as_of).total_seconds()
    if 0 <= age_seconds <= FRESH_REFERENCE_MAX_AGE_SECONDS and price_service is not None:
        try:
            price = await price_service.get_cached_price(
                asset_symbol, REFERENCE_MARKET, force_refresh=True, allow_coingecko=False
            )
            if price is not None:
                return Decimal(str(price)), f"price_service:{REFERENCE_MARKET}"
        except Exception as exc:
            log.warning("chart reference price fetch failed: error_type=%s", type(exc).__name__)
    return None, None


async def evaluate_chart_plausibility(
    chart_levels: dict,
    as_of: datetime,
    *,
    candle_store: Any = None,
    price_service: Any = None,
    now: Optional[datetime] = None,
) -> dict:
    """Full annotation for the card and the stored record. Never raises."""
    result: dict[str, Any] = {
        "status": _STATUS_UNVERIFIABLE,
        "asset_symbol": None,
        "reference_price": None,
        "reference_source": None,
        "market": REFERENCE_MARKET,
        "geometry": "not_checked",
        "out_of_band": [],
        "reason": None,
    }
    try:
        if as_of is None:
            # Reviewer LOW 4: never fall back to "now" — that would compare an old chart to today's price.
            result["reason"] = "no_timestamp"
            result["geometry"] = geometry_check(chart_levels.get("levels") if isinstance(chart_levels, dict) else [])
            if result["geometry"] == "broken":
                result["status"] = _STATUS_FLAGGED
            return result
        levels = chart_levels.get("levels") if isinstance(chart_levels, dict) else None
        if not isinstance(levels, list):
            levels = []
        symbol = normalize_chart_asset((chart_levels or {}).get("asset"))
        result["asset_symbol"] = symbol
        result["geometry"] = geometry_check(levels)
        if symbol is None:
            result["status"] = _STATUS_NO_ASSET
        else:
            ref, source = await reference_price_at(
                symbol, as_of, candle_store=candle_store, price_service=price_service, now=now
            )
            if ref is not None:
                result["reference_price"] = str(ref)
                result["reference_source"] = source
                result["out_of_band"] = band_check(levels, ref)
        flagged = bool(result["out_of_band"]) or result["geometry"] == "broken"
        if flagged:
            result["status"] = _STATUS_FLAGGED
        elif result["reference_price"] is not None:
            result["status"] = _STATUS_OK
        # else stays UNVERIFIABLE (no usable reference) or NO_ASSET
    except Exception as exc:
        log.warning("chart plausibility evaluation failed: error_type=%s", type(exc).__name__)
        result["status"] = _STATUS_UNVERIFIABLE
    return result
