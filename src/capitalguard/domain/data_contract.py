"""Stage-1 Core data contract (owner decisions 2026-12-22 19:37 Aden).

One Core model for target shares and weighted entry levels. Every value carries
its source; an unknown share/weight is None, never 0; each share is bound to its
own target (TPn) and each weight to its own entry level. This module classifies
only — it never invents a value, never normalizes a stated allocation, and
never blocks the price path: an incomplete/conflicting allocation blocks money
only, while lifecycle and target hits keep running.

Share semantics (owner):
- complete (100%, source dust down to 99.9% declared): official measurement.
- stated but under 100% with every target bound: kept exactly as written, the
  remainder is declared residual/unallocated, never normalized or completed.
- over 100%, explicit zero, negative, or a target without a bound share while
  others state one (incomplete/conflicting): path runs, money blocked.
- absent entirely: official result is SHARES_UNKNOWN; an equal split may only
  appear as a separate labeled scenario outside the denominator.

Entry semantics (owner): N levels, no count limit. Stated weights fund each
level as written (under 100% leaves a declared unallocated remainder; over
100%/conflicting blocks money). No stated weights: the path runs, activations
are recorded per level, and the aggregate return/R stay unresolved — no equal
weights, no first-leg-only result. A first-level R may only be shown as a
labeled estimate outside the official result and denominator.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from enum import Enum
from typing import Any, Optional, Sequence

CONTRACT_VERSION = "S1"
DUST_FLOOR = Decimal("99.9")  # existing engine tolerance: >=99.9 stated is complete, remainder declared


class ShareSource(str, Enum):
    STATED = "STATED"                        # printed in the source, bound to this target
    USER_CORRECTED = "USER_CORRECTED"        # documented user correction
    ASSUMED_EQUAL_SCENARIO = "ASSUMED_EQUAL_SCENARIO"  # system scenario only, never official
    UNKNOWN = "UNKNOWN"                      # not stated: value is None, never 0
    CONFLICTING = "CONFLICTING"              # stated but cannot be bound/trusted as written


class SharesStatus(str, Enum):
    COMPLETE = "COMPLETE"
    PARTIAL_DECLARED = "PARTIAL_DECLARED"    # all bound, sum < 100: remainder declared, no normalization
    OVER_100 = "OVER_100"
    INCOMPLETE_BINDING = "INCOMPLETE_BINDING"  # some targets bound, others not
    CONFLICTING = "CONFLICTING"              # zero/negative/duplicate/conflicting binding
    UNKNOWN = "UNKNOWN"                      # nothing stated
    SINGLE_TARGET = "SINGLE_TARGET"          # one target, no share needed: whole position


class EntryWeightsStatus(str, Enum):
    SINGLE = "SINGLE"
    COMPLETE = "COMPLETE"
    PARTIAL_DECLARED = "PARTIAL_DECLARED"    # weights sum < 100: remainder declared unallocated
    OVER_100 = "OVER_100"
    INCOMPLETE_BINDING = "INCOMPLETE_BINDING"
    CONFLICTING = "CONFLICTING"
    UNKNOWN = "UNKNOWN"                      # levels stated, weights not: return unresolved


def _dec(value: Any) -> Optional[Decimal]:
    if value is None or value == "":
        return None
    try:
        d = Decimal(str(value).replace(",", "").strip())
    except (InvalidOperation, ValueError, TypeError):
        return None
    return d if d.is_finite() else None


def _s(value: Optional[Decimal]) -> Optional[str]:
    return None if value is None else format(value.normalize(), "f")


@dataclass(frozen=True)
class TargetLevel:
    n: int
    price: Optional[Decimal]
    share_pct: Optional[Decimal] = None          # None = unknown, never 0
    share_source: ShareSource = ShareSource.UNKNOWN
    evidence: Optional[str] = None               # the source clause that bound this share

    def to_dict(self) -> dict:
        return {"n": self.n, "price": _s(self.price), "share_pct": _s(self.share_pct),
                "share_source": self.share_source.value, "evidence": self.evidence}


@dataclass(frozen=True)
class EntryLevel:
    n: int
    price: Optional[Decimal]
    weight_pct: Optional[Decimal] = None         # None = unknown, never 0, never equal-split
    weight_source: ShareSource = ShareSource.UNKNOWN
    evidence: Optional[str] = None

    def to_dict(self) -> dict:
        return {"n": self.n, "price": _s(self.price), "weight_pct": _s(self.weight_pct),
                "weight_source": self.weight_source.value, "evidence": self.evidence}


def classify_shares(targets: Sequence[TargetLevel]) -> dict:
    """The share-source axis. Money may be computed only for COMPLETE,
    PARTIAL_DECLARED (realized legs only, remainder declared) and SINGLE_TARGET."""
    targets = list(targets)
    if len(targets) <= 1 and all(t.share_pct is None for t in targets):
        status, total = SharesStatus.SINGLE_TARGET, Decimal(100) if targets else None
        return _shares_axis(status, total, targets)
    stated = [t for t in targets if t.share_pct is not None]
    if any(not t.share_pct.is_finite() for t in stated):
        return _shares_axis(SharesStatus.CONFLICTING, None, targets)
    if not stated:
        return _shares_axis(SharesStatus.UNKNOWN, None, targets)
    if any(t.share_source == ShareSource.CONFLICTING for t in targets):
        return _shares_axis(SharesStatus.CONFLICTING, sum(t.share_pct for t in stated), targets)
    if len(stated) != len(targets):
        return _shares_axis(SharesStatus.INCOMPLETE_BINDING, sum(t.share_pct for t in stated), targets)
    total = sum(t.share_pct for t in stated)
    if any(t.share_pct <= 0 or t.share_pct > 100 for t in stated):
        return _shares_axis(SharesStatus.CONFLICTING, total, targets)
    if total > 100:
        return _shares_axis(SharesStatus.OVER_100, total, targets)
    if total >= DUST_FLOOR:
        return _shares_axis(SharesStatus.COMPLETE, total, targets)
    return _shares_axis(SharesStatus.PARTIAL_DECLARED, total, targets)


def _shares_axis(status: SharesStatus, total: Optional[Decimal], targets: list) -> dict:
    money_ok = status in {SharesStatus.COMPLETE, SharesStatus.PARTIAL_DECLARED, SharesStatus.SINGLE_TARGET}
    remainder = (Decimal(100) - total) if total is not None else None  # negative when over 100: declared, never hidden
    return {
        "status": status.value,
        "total_pct": _s(total),
        # The unallocated remainder never disappears: declared beside any realized part.
        "unallocated_pct": _s(remainder),
        "residual_pct": _s(remainder),
        "money_blocked": not money_ok,
        "path_blocked": False,  # shares never block lifecycle/hits (owner decision)
        "denominator_eligible": status in {SharesStatus.COMPLETE, SharesStatus.SINGLE_TARGET},
        "targets": [t.to_dict() for t in targets],
    }


def classify_entry_weights(levels: Sequence[EntryLevel]) -> dict:
    levels = list(levels)
    if len(levels) <= 1:
        status = EntryWeightsStatus.SINGLE
        total = levels[0].weight_pct if levels else None
        return _entry_axis(status, total, levels)
    stated = [lv for lv in levels if lv.weight_pct is not None]
    if any(not lv.weight_pct.is_finite() for lv in stated):
        return _entry_axis(EntryWeightsStatus.CONFLICTING, None, levels)
    if not stated:
        return _entry_axis(EntryWeightsStatus.UNKNOWN, None, levels)
    if any(lv.weight_source == ShareSource.CONFLICTING for lv in levels):
        return _entry_axis(EntryWeightsStatus.CONFLICTING, sum(lv.weight_pct for lv in stated), levels)
    if len(stated) != len(levels):
        return _entry_axis(EntryWeightsStatus.INCOMPLETE_BINDING, sum(lv.weight_pct for lv in stated), levels)
    total = sum(lv.weight_pct for lv in stated)
    if any(lv.weight_pct <= 0 or lv.weight_pct > 100 for lv in stated):
        return _entry_axis(EntryWeightsStatus.CONFLICTING, total, levels)
    if total > 100:
        return _entry_axis(EntryWeightsStatus.OVER_100, total, levels)
    if total >= DUST_FLOOR:
        return _entry_axis(EntryWeightsStatus.COMPLETE, total, levels)
    return _entry_axis(EntryWeightsStatus.PARTIAL_DECLARED, total, levels)


def _entry_axis(status: EntryWeightsStatus, total: Optional[Decimal], levels: list) -> dict:
    money_ok = status in {EntryWeightsStatus.SINGLE, EntryWeightsStatus.COMPLETE,
                          EntryWeightsStatus.PARTIAL_DECLARED}
    remainder = (Decimal(100) - total) if total is not None and len(levels) > 1 else None
    return {
        "status": status.value,
        "level_count": len(levels),
        "total_weight_pct": _s(total),
        "unallocated_pct": _s(remainder),
        "residual_pct": _s(remainder),
        "money_blocked": not money_ok,
        "return_unresolved": not money_ok and len(levels) > 1,
        "path_blocked": False,  # activations are recorded per level regardless of weights
        "levels": [lv.to_dict() for lv in levels],
    }


def equal_split_scenario_shares(count: int) -> list[Decimal]:
    """Equal shares for the separate labeled scenario only. Never written into
    the official target levels and never enters a denominator."""
    if count <= 0:
        return []
    each = Decimal(100) / Decimal(count)
    shares = [each] * (count - 1)
    shares.append(Decimal(100) - each * (count - 1))
    return shares


def targets_from_reading(reading_targets: Sequence[Any], *, bound: Optional[Sequence[Optional[Decimal]]] = None,
                         evidence: Optional[Sequence[Optional[str]]] = None,
                         conflicting: bool = False) -> list[TargetLevel]:
    """Bind reading targets to shares. `bound` is the source-evidence binding
    (one entry per target, None = not bound in the source); without it, a share
    is STATED only when the reading itself marks it observed. A model-inferred
    percentage is never a stated share."""
    out: list[TargetLevel] = []
    for i, t in enumerate(reading_targets or [], 1):
        if not isinstance(t, dict):
            out.append(TargetLevel(i, _dec(t)))
            continue
        price = _dec(t.get("price"))
        if bound is not None:
            share = bound[i - 1] if i - 1 < len(bound) else None
            source = ShareSource.STATED if share is not None else ShareSource.UNKNOWN
            if conflicting and share is not None:
                source = ShareSource.CONFLICTING
        elif t.get("pct_observed") is True:
            share = _dec(t.get("close_percent", t.get("pct")))
            source = ShareSource.STATED if share is not None else ShareSource.UNKNOWN
        elif t.get("pct_assumed") is True:
            share, source = None, ShareSource.UNKNOWN  # legacy assumed split is not a stated share
        else:
            share, source = None, ShareSource.UNKNOWN
        ev = evidence[i - 1] if evidence and i - 1 < len(evidence) else None
        out.append(TargetLevel(i, price, share, source, ev))
    return out


def entries_from_legs(legs: Sequence[Any]) -> list[EntryLevel]:
    out: list[EntryLevel] = []
    for i, leg in enumerate(legs or [], 1):
        if not isinstance(leg, dict):
            out.append(EntryLevel(i, _dec(leg)))
            continue
        weight = _dec(leg.get("weight_pct", leg.get("weight")))
        source = ShareSource.STATED if weight is not None else ShareSource.UNKNOWN
        out.append(EntryLevel(int(leg.get("n") or i), _dec(leg.get("price")), weight, source,
                              leg.get("evidence")))
    out.sort(key=lambda lv: lv.n)
    return out


def axes_model(*, lifecycle: Optional[str], hits: Sequence[dict], money: Optional[dict],
               shares_axis: dict, entry_axis: Optional[dict] = None) -> dict:
    """The four separate Core axes: lifecycle / hits / money / share source
    (plus entry weights). No axis borrows another axis's verdict."""
    return {
        "contract_version": CONTRACT_VERSION,
        "lifecycle": lifecycle,
        "hits": list(hits),
        "money": money,
        "share_source": shares_axis,
        "entry_weights": entry_axis,
    }
