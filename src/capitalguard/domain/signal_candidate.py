"""SignalCandidate: the versioned, immutable contract between reading a forwarded post and creating anything from it
(Smart Forwarding V4.1, M3 gate (a)). A candidate is data only: it creates nothing, tracks nothing and is not a trade.
The single creation hinge (and the first WATCH writer) will take a candidate; nothing reads it yet.
The values are the reader's values as stated; the market is carried with a flag that says whether it was stated in the post
or assumed (NULL market means Futures everywhere in this system)."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, Mapping, Optional, Tuple

CONTRACT_VERSION = 1
_SIDES = {"LONG", "SHORT"}
_MARKETS = {"Futures", "Spot"}


class CandidateError(ValueError):
    """The reading is not a usable candidate (class only, never provider text)."""


@dataclass(frozen=True)
class CandidateTarget:
    price: Decimal
    close_percent: float = 0.0


@dataclass(frozen=True)
class SignalCandidate:
    asset: str
    side: str
    entry: Decimal
    stop_loss: Decimal
    targets: Tuple[CandidateTarget, ...]
    market: str                       # "Futures" | "Spot"
    market_assumed: bool              # True when the post did not state the market
    original_published_at: Optional[datetime]
    channel_id: Optional[int] = None
    channel_title: Optional[str] = None
    source_kind: str = "FORWARD"
    values_basis: str = "STATED"      # STATED | CHART (chart levels are inferred, never stated)
    review_flags: Tuple[str, ...] = ()
    contract_version: int = CONTRACT_VERSION


def _dec(v: Any) -> Decimal:
    try:
        d = Decimal(str(v))
    except Exception as exc:  # noqa: BLE001 - any non-number is unusable
        raise CandidateError("NUMBER_INVALID") from exc
    if not d.is_finite() or d <= 0:
        raise CandidateError("NUMBER_INVALID")
    return d


def from_reading(
    data: Mapping[str, Any],
    *,
    original_published_at: Optional[datetime] = None,
    channel_info: Optional[Mapping[str, Any]] = None,
    source_kind: str = "FORWARD",
) -> SignalCandidate:
    """Build a candidate from a routed reading (the `data` of an AI_PARSED decision). Pure: no I/O."""
    side = str(data.get("side") or "").upper()
    if side not in _SIDES:
        raise CandidateError("SIDE_INVALID")
    asset = str(data.get("asset") or "").strip().upper()
    if not asset:
        raise CandidateError("ASSET_INVALID")
    raw_targets = data.get("targets") or []
    if not raw_targets:
        raise CandidateError("TARGETS_INVALID")
    targets = tuple(CandidateTarget(_dec(t.get("price")), float(t.get("close_percent") or 0.0)) for t in raw_targets)
    stated = str(data.get("market") or "").strip().upper()
    market = "Spot" if stated == "SPOT" else "Futures"
    channel = channel_info or {}
    return SignalCandidate(
        asset=asset,
        side=side,
        entry=_dec(data.get("entry")),
        stop_loss=_dec(data.get("stop_loss")),
        targets=targets,
        market=market,
        market_assumed=stated not in {"SPOT", "FUTURES"},
        original_published_at=original_published_at,
        channel_id=int(channel["id"]) if channel.get("id") else None,
        channel_title=channel.get("title"),
        source_kind=source_kind,
        values_basis="CHART" if str(data.get("values_basis") or "").upper() == "CHART" else "STATED",
        review_flags=tuple(sorted(set(data.get("review_flags") or ()))),
    )
