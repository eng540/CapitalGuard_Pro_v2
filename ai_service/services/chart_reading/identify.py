"""Asset and timeframe identification from chart text regions.

Inputs are text candidates the vision model read from specific image regions
(title bar, watermarks). Watermarks and promotional text are never asset
candidates on their own. A symbol-list mismatch means UNSUPPORTED_FOR_VENUE,
never "asset does not exist". Timeframe is parsed from a known interval set
or reported unknown; it is never guessed.
"""
from __future__ import annotations

import re
from typing import Callable, Optional, Sequence

from .models import ChartDateStatus, Identification, VenueSupport

# Pair tokens: BASEQUOTE with a known quote currency, or BASE/QUOTE.
_PAIR_RE = re.compile(r"\b([A-Z0-9]{2,10})(USDT|USDC|USD|BTC|ETH)\b")
_SLASH_PAIR_RE = re.compile(r"\b([A-Z0-9]{2,10})/(USDT|USDC|USD|BTC|ETH)\b")

_TF_RE = re.compile(r"\b(1m|3m|5m|15m|30m|45m|1h|2h|4h|6h|8h|12h|1d|3d|1w|1M|1D|1W|1H|4H)\b")
_TF_NORMALIZE = {t.upper(): t.lower() for t in
                 ("1m", "3m", "5m", "15m", "30m", "45m", "1h", "2h", "4h",
                  "6h", "8h", "12h", "1d", "3d", "1w", "1M")}
_TF_NORMALIZE["1M"] = "1M"  # month stays uppercase by convention


def _pairs_in(text: str) -> list[str]:
    found = [f"{m.group(1)}{m.group(2)}" for m in _SLASH_PAIR_RE.finditer(text)]
    found += [f"{m.group(1)}{m.group(2)}" for m in _PAIR_RE.finditer(text)]
    seen: list[str] = []
    for p in found:
        if p not in seen:
            seen.append(p)
    return seen


def _pair_from(text: str) -> Optional[str]:
    pairs = _pairs_in(text)
    return pairs[0] if pairs else None


def _timeframe_from(text: str) -> Optional[str]:
    m = _TF_RE.search(text)
    if not m:
        return None
    return _TF_NORMALIZE.get(m.group(1), m.group(1))


def identify(
    title_bar: Optional[str],
    watermarks: Sequence[str],
    symbol_supported: Callable[[str], bool],
    chart_date_status: ChartDateStatus = ChartDateStatus.UNKNOWN,
) -> Identification:
    """Identify asset/timeframe from region-tagged text candidates.

    Title bar is the only authoritative asset source. Watermark candidates are
    recorded as conflicts when they disagree, and are used only to reject on
    ambiguity, never as the asset source.
    """
    conflicts = []
    title = (title_bar or "").strip()
    if not title:
        return Identification(None, None, chart_date_status, None,
                              rejected="no_title_bar")

    title_pairs = _pairs_in(title)
    if len(title_pairs) > 1:
        # A title bar naming two different pairs is ambiguous: fail closed
        # rather than silently selecting the first.
        return Identification(None, _timeframe_from(title), chart_date_status,
                              None, tuple(f"title_pairs:{p}" for p in title_pairs),
                              rejected="ambiguous_title_bar")
    asset = title_pairs[0] if title_pairs else None
    timeframe = _timeframe_from(title)

    for wm in watermarks or []:
        wm_pair = _pair_from(str(wm))
        if wm_pair and asset and wm_pair != asset:
            conflicts.append(f"watermark_conflict:{wm_pair}")

    if not asset:
        return Identification(None, timeframe, chart_date_status, None,
                              tuple(conflicts), rejected="asset_not_identified")

    support = VenueSupport.SUPPORTED if symbol_supported(asset) \
        else VenueSupport.UNSUPPORTED_FOR_VENUE

    if conflicts:
        # A conflicting watermark on an identified asset is ambiguous: reject
        # rather than pick silently.
        return Identification(asset, timeframe, chart_date_status, support,
                              tuple(conflicts), rejected="conflicting_watermark")

    return Identification(asset, timeframe, chart_date_status, support, ())
