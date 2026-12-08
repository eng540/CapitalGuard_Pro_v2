"""SignalCandidate: the versioned, immutable contract between reading a forwarded post and creating anything from it
(Smart Forwarding V4.1, M3 gate (a)). A candidate is data only: it creates nothing, tracks nothing and is not a trade.
The single creation hinge (and the first WATCH writer) will take a candidate; nothing reads it yet.
The values are the reader's values as stated; the market is carried with a flag that says whether it was stated in the post
or assumed (NULL market means Futures everywhere in this system)."""
from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, Mapping, Optional, Tuple

CONTRACT_VERSION = 1
_SIDES = {"LONG", "SHORT"}
_ENTRY_KINDS = {"LIMIT", "MARKET", "ZONE", "LADDER"}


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
    entry_kind: str = "LIMIT"         # LIMIT | MARKET | ZONE | LADDER; `entry` is always a number here (see from_reading)
    entry_high: Optional[Decimal] = None   # the second entry of a range/zone/ladder, when the post gave one
    source_message_id: Optional[int] = None  # with channel_id the stable identity of the post (never the title)
    source_text_sha256: Optional[str] = None  # fingerprint of the post text, for the dedup fingerprint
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


def _pct(v: Any) -> float:
    try:
        p = float(v or 0.0)
    except (TypeError, ValueError) as exc:
        raise CandidateError("CLOSE_PERCENT_INVALID") from exc
    if not math.isfinite(p) or p < 0 or p > 100:
        raise CandidateError("CLOSE_PERCENT_INVALID")
    return p


def from_reading(
    data: Mapping[str, Any],
    *,
    original_published_at: Optional[datetime] = None,
    channel_info: Optional[Mapping[str, Any]] = None,
    source_kind: str = "FORWARD",
    source_message_id: Optional[int] = None,
    source_text: Optional[str] = None,
) -> SignalCandidate:
    """Build a candidate from a routed reading (the `data` of an AI_PARSED decision). Pure: no I/O.
    Entry rule: a candidate always carries a numeric entry. A MARKET/ZONE reading with no number (entry pending) is refused
    with ENTRY_PENDING; the caller resolves it (the candle price at the ORIGINAL post time) before building a candidate.
    A market the post states but the system does not know (e.g. "Margin") is refused with MARKET_UNKNOWN, never folded
    into an assumed Futures; only a missing market is assumed."""
    side = str(data.get("side") or "").upper()
    if side not in _SIDES:
        raise CandidateError("SIDE_INVALID")
    asset = str(data.get("asset") or "").strip().upper()
    if not asset:
        raise CandidateError("ASSET_INVALID")
    raw_targets = data.get("targets") or []
    if not raw_targets:
        raise CandidateError("TARGETS_INVALID")
    targets = tuple(CandidateTarget(_dec(t.get("price")), _pct(t.get("close_percent"))) for t in raw_targets)
    stated = str(data.get("market") or "").strip().upper()
    if stated not in {"", "SPOT", "FUTURES"}:
        raise CandidateError("MARKET_UNKNOWN")
    market = "Spot" if stated == "SPOT" else "Futures"
    entry_kind = str(data.get("entry_kind") or "").strip().upper()
    entry_kind = entry_kind if entry_kind in _ENTRY_KINDS else "LIMIT"
    if data.get("entry") is None and entry_kind in {"MARKET", "ZONE"}:
        raise CandidateError("ENTRY_PENDING")
    entry = _dec(data.get("entry"))
    entry_high = None
    if data.get("entry_high") not in (None, ""):
        entry_high = _dec(data.get("entry_high"))
        if entry_high == entry:
            entry_high = None
    if source_message_id is not None and (not isinstance(source_message_id, int) or isinstance(source_message_id, bool) or source_message_id <= 0):
        raise CandidateError("SOURCE_MESSAGE_INVALID")
    channel = channel_info or {}
    return SignalCandidate(
        asset=asset,
        side=side,
        entry=entry,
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
        entry_kind=entry_kind,
        entry_high=entry_high,
        source_message_id=source_message_id,
        source_text_sha256=hashlib.sha256(" ".join(source_text.split()).encode("utf-8")).hexdigest() if source_text else None,
    )
