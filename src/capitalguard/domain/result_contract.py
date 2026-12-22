"""PR A (owner directive Telegram 153857997, 2026-12-16): the single Core result contract.

One contract for the simulation card and for aggregated performance. Core alone computes and
aggregates; Telegram, the channel and Web render these values with their unit, denominator and
basis (owner control 1: no parallel implementation, no second display engine, no duplicated
financial arithmetic in an interface). The rules encoded here (owner controls 2 and 3):

- a ratio is never emitted without its denominator and its named scope;
- a measured 0 is BREAKEVEN, a real value: never "unavailable" and never a LOSS;
- "no result" is None, never a silent 0; a missing price is unavailable, not 0;
- unknown exit shares: no total return, no R, and an equal split never enters the official
  result, the summary or R (it may only appear later as an explicitly labeled separate scenario);
- a partial result declares its residual; a partial R is flagged, never shown as total;
- "net after costs" is allowed only when costs were actually computed;
- the close reason (why the trade ended) is separate from the sign of the measured result:
  "closed by stop" can carry a positive net, and says nothing about the sign by itself;
- DECLARED (what the source stated) and MEASURED (what the engine recomputed) are both carried;
  they are not called contradictory until they share one basis.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum
from typing import Any, Mapping, Optional, Sequence

CONTRACT_VERSION = "A1"
Q2 = Decimal("0.01")


class ResultUnit(str, Enum):
    PRICE_RETURN_PCT = "PRICE_RETURN_PCT"  # unleveraged price return; never a capital/portfolio return
    R_MULTIPLE = "R_MULTIPLE"              # multiples of the initial stored risk of the same scope


class ResultBasis(str, Enum):
    MEASURED = "MEASURED"                  # recomputed from stored engine events
    DECLARED = "DECLARED"                  # what the source itself stated
    WEIGHTED_EXITS = "WEIGHTED_EXITS"      # stored row, volume-weighted exits
    LEGACY_LAST_EXIT = "LEGACY_LAST_EXIT"  # stored legacy row, last exit only
    EXITS_INCOMPLETE = "EXITS_INCOMPLETE"  # stored row, exits known incomplete


class CloseReason(str, Enum):
    TARGETS = "TARGETS"
    STOP = "STOP"
    EXPIRED = "EXPIRED"
    MANUAL = "MANUAL"
    OPEN = "OPEN"
    NOT_ENTERED = "NOT_ENTERED"
    UNKNOWN = "UNKNOWN"


class Availability(str, Enum):
    MEASURED = "MEASURED"                            # a real value exists (a measured 0 included)
    PARTIAL_REALIZED_ONLY = "PARTIAL_REALIZED_ONLY"  # realized legs only; residual declared alongside
    NOT_ENTERED = "NOT_ENTERED"                      # never activated: no result, not 0
    SHARES_UNKNOWN = "SHARES_UNKNOWN"                # exit shares not stated: no total return, no R
    SHARES_INVALID = "SHARES_INVALID"                # stated shares over/conflicting: money blocked, path ran
    ENTRY_WEIGHTS_UNRESOLVED = "ENTRY_WEIGHTS_UNRESOLVED"  # entry levels without stated weights: return unresolved
    RISK_UNCALCULABLE = "RISK_UNCALCULABLE"          # entry == stop: no risk basis, R and blend uncalculable
    INVALID_VALUE = "INVALID_VALUE"                  # a MEASURED record whose value is not a finite number
    NO_RESULT = "NO_RESULT"                          # unavailable; never rendered as 0


class ResultSign(str, Enum):
    WIN = "WIN"
    LOSS = "LOSS"
    BREAKEVEN = "BREAKEVEN"
    NONE = "NONE"


def classify_sign(value: Optional[Decimal]) -> ResultSign:
    """The only sign classifier under the contract. A measured 0 is BREAKEVEN, never a LOSS; None has no sign."""
    if value is None:
        return ResultSign.NONE
    if value > 0:
        return ResultSign.WIN
    if value < 0:
        return ResultSign.LOSS
    return ResultSign.BREAKEVEN


def may_label_net_after_costs(costs_included: bool) -> bool:
    """"Net after costs" is allowed only when costs were actually computed. Nothing here ever computes them."""
    return costs_included is True


# CG-A05: no official result computes fees, funding or slippage, so every contract declares that
# beside the number instead of letting a silent zero be read as "net". One label, every surface.
COSTS_LABEL_AR = "قبل الرسوم والتمويل والانزلاق — لم تُحتسب"


def costs_declaration() -> dict:
    return {"included": False, "fees": "NOT_INCLUDED", "funding": "NOT_INCLUDED",
            "slippage": "NOT_INCLUDED", "label_ar": COSTS_LABEL_AR}


def _dec(value: Any) -> Optional[Decimal]:
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value).replace(",", ""))
    except Exception:  # noqa: BLE001 - malformed input is unavailable, never a crash
        return None


def _qs(value: Optional[Decimal]) -> Optional[str]:
    return None if value is None else str(value.quantize(Q2))


def _exact(value: Optional[Decimal]) -> Optional[str]:
    """Unrounded machine value: full precision, plain notation, no display rounding."""
    return None if value is None else format(value.normalize(), "f")


_STATUS_TO_CLOSE_REASON = {
    "CLOSED_STOP": CloseReason.STOP,
    "CLOSED_TARGETS": CloseReason.TARGETS,
    "OPEN": CloseReason.OPEN,
    "NOT_ENTERED": CloseReason.NOT_ENTERED,
    "INVALIDATED_PRE_ENTRY": CloseReason.NOT_ENTERED,
    "CLOSED_UNVERIFIABLE": CloseReason.UNKNOWN,
}


def measurement_contract(measurement: Mapping[str, Any], claim: Optional[Mapping[str, Any]] = None, *,
                         scope: str = "SIMULATION", market: Optional[str] = None,
                         market_basis: Optional[str] = None,
                         raw_pnl: Optional[Decimal] = None, raw_r: Optional[Decimal] = None,
                         raw_realized: Optional[Decimal] = None,
                         raw_unallocated: Optional[Decimal] = None) -> dict:  # noqa: C901
    """Map one replay-measurement result dict onto the contract. Read-only: nothing in the
    measurement is changed, recomputed differently, or smoothed. `claim` (what the source stated)
    is carried next to the measured value under its own basis; the two are not judged here.
    `raw_pnl`/`raw_r` are the unrounded engine values: sign and availability are decided on them,
    never on the rounded display strings, so a true tiny non-zero result is never read as breakeven."""
    status = str(measurement.get("status") or "")
    pnl = raw_pnl if raw_pnl is not None else _dec(measurement.get("pnl_pct"))
    r_mult = raw_r if raw_r is not None else _dec(measurement.get("r_multiple"))
    note = measurement.get("pnl_note")
    notes: list[str] = []
    any_hit = any(t.get("hit") for t in measurement.get("targets") or [])
    # Raw shares decide completeness and R status; the rounded strings are display-only, so a
    # sub-rounding residual (e.g. 0.004%) can never pass as complete.
    realized = raw_realized * 100 if raw_realized is not None else _dec(measurement.get("realized_pct"))
    residual = _dec(measurement.get("residual_pct"))
    unallocated = raw_unallocated * 100 if raw_unallocated is not None else _dec(measurement.get("unallocated_pct"))
    fallback_legs = [str(x) for x in measurement.get("planned_price_fallback") or []]
    if fallback_legs:
        # the plan supplied these prices; they are never presented as observed timed prices
        notes.append("PLANNED_PRICE_FALLBACK:" + ",".join(fallback_legs))

    complete = realized is not None and realized >= Decimal("100")
    if status in {"NOT_ENTERED", "INVALIDATED_PRE_ENTRY"}:
        availability = Availability.NOT_ENTERED
    elif note in {"ENTRY_WEIGHTS_UNRESOLVED", "ENTRY_WEIGHTS_INVALID"}:
        availability = Availability.ENTRY_WEIGHTS_UNRESOLVED
    elif note == "SHARES_INVALID":
        availability = Availability.SHARES_INVALID
    elif note == "NO_RISK_BASIS":
        availability = Availability.RISK_UNCALCULABLE  # uncalculable risk is its own reason, never "unknown shares"
    elif note == "INVALID_PRICE":
        availability = Availability.INVALID_VALUE  # explicit malformed input: primary reason, distinct from missing
        for secondary in measurement.get("pnl_note_secondary") or []:
            notes.append("SECONDARY:" + str(secondary))  # every simultaneous cause, deterministic order
    elif pnl is None and (status in {"CLOSED_STOP", "CLOSED_TARGETS"} or any_hit):
        availability = Availability.SHARES_UNKNOWN  # legs exist but their shares were never stated
    elif pnl is None and status == "OPEN":
        availability = Availability.NO_RESULT
        notes.append("OPEN_NO_REALIZED_LEGS")
    elif pnl is None:
        availability = Availability.NO_RESULT
    else:
        # Economic completeness is allocation coverage, not the replay lifecycle state: an OPEN
        # replay whose funded allocation is 100% settled is fully measured (no invented close).
        if realized is not None and realized >= Decimal("100"):
            availability = Availability.MEASURED
            if status == "OPEN":
                notes.append("OPEN_FULLY_REALIZED")
        elif status in {"OPEN", "CLOSED_UNVERIFIABLE"} or note == "REALIZED_PART_ONLY" or not complete:
            availability = Availability.PARTIAL_REALIZED_ONLY
            notes.append("REALIZED_PART_ONLY")
        else:
            availability = Availability.MEASURED

    close_reason = _STATUS_TO_CLOSE_REASON.get(status, CloseReason.UNKNOWN)

    r_block: Optional[dict[str, Any]] = None
    if r_mult is not None:
        # R exists only because the scope has a stored, comparable initial risk; it is partial when
        # the funded allocation is not fully settled, so it can never be shown as a total R.
        r_block = {"value": _qs(r_mult), "value_exact": _exact(r_mult),
                   "unit": ResultUnit.R_MULTIPLE.value,
                   "partial": not complete}

    declared: Optional[dict[str, Any]] = None
    if claim:
        declared = {"final": claim.get("final"), "stated_pct": claim.get("stated_pct"),
                    "basis": ResultBasis.DECLARED.value,
                    "comparison": None}  # no verdict before declared and measured share one basis

    return {
        "contract_version": CONTRACT_VERSION,
        "value": _qs(pnl),
        "value_exact": _exact(pnl),
        "unit": ResultUnit.PRICE_RETURN_PCT.value,
        "availability": availability.value,
        # Only an actually measured value counts into a denominator; every unavailable reason is 0.
        # Only a complete measured result enters a denominator; partial/incomplete
        # allocations are declared beside it and counted separately, never inside.
        "denominator": 1 if availability == Availability.MEASURED and complete else 0,
        "scope": scope,
        "basis": ResultBasis.MEASURED.value,
        "sign": classify_sign(pnl).value,
        "close_reason": close_reason.value,
        "lifecycle": status,
        "realized_pct": _qs(realized),
        "realized_exact": _exact(realized),
        "residual_pct": _qs(residual),
        "unallocated_pct": _qs(unallocated),
        "unallocated_exact": _exact(unallocated),
        "complete": complete,
        "r_multiple": r_block,
        "costs_included": False,
        "costs": costs_declaration(),
        "net_after_costs_label_allowed": may_label_net_after_costs(False),
        "declared": declared,
        "market": market,
        "market_basis": market_basis,
        "notes": notes,
        **({"axes": measurement["axes"]} if isinstance(measurement.get("axes"), dict) else {}),
        **({"equal_split_scenario": measurement["equal_split_scenario"]}
           if isinstance(measurement.get("equal_split_scenario"), dict) else {}),
        **({"estimated_first_level_r": measurement["estimated_first_level_r"]}
           if isinstance(measurement.get("estimated_first_level_r"), dict) else {}),
    }


def aggregation_contract(*, scope: str, total: int, winning: int, losing: int, breakeven: int,
                         aggregate: Optional[Decimal], weighted: int, legacy: int, incomplete: int,
                         unavailable: Optional[Mapping[str, int]] = None) -> dict:
    """The aggregate basis for one named scope. The headline number is the additive sum of
    closed-trade unleveraged price returns over an explicit denominator - never a capital or
    portfolio return - and the basis mix of the rows behind it is stated, never hidden.
    Unavailable rows never enter the denominator: they are counted separately under `excluded`
    with their availability reason. The sign comes from the raw aggregate, before any rounding."""
    total = int(total or 0)
    winning, losing, breakeven = int(winning or 0), int(losing or 0), int(breakeven or 0)
    weighted, legacy, incomplete = int(weighted or 0), int(legacy or 0), int(incomplete or 0)
    raw = _dec(aggregate)
    if total > 0 and raw is not None:
        availability = Availability.MEASURED
        value = _qs(raw)
    else:
        availability = Availability.NO_RESULT  # an empty scope is "no sample", never 0%
        value = None
    win_rate = (Decimal(winning) / Decimal(total) * 100) if total > 0 else None
    return {
        "contract_version": CONTRACT_VERSION,
        "kind": "SUM_OF_TRADE_PRICE_RETURNS",
        "value": value,
        "value_exact": _exact(raw) if value is not None else None,
        "unit": ResultUnit.PRICE_RETURN_PCT.value,
        "availability": availability.value,
        "denominator": total,
        "measured_count": total,
        "excluded": {str(k): int(v) for k, v in (unavailable or {}).items()},
        "scope": scope,
        "not_capital_return": True,
        "costs_included": False,
        "costs": costs_declaration(),
        "net_after_costs_label_allowed": may_label_net_after_costs(False),
        "sign": classify_sign(raw if total > 0 else None).value,
        "counts": {"winning": winning, "losing": losing, "breakeven": breakeven},
        "basis_mix": {ResultBasis.WEIGHTED_EXITS.value: weighted,
                      ResultBasis.LEGACY_LAST_EXIT.value: legacy,
                      ResultBasis.EXITS_INCOMPLETE.value: incomplete},
        "win_rate_pct": {"value": _qs(win_rate), "numerator": winning, "denominator": total},
    }


def batch_contract(contracts: Sequence[Mapping[str, Any]], *, scope: str) -> dict:
    """One batch denominator rule for a list of measurement contracts (the simulation record,
    a channel batch): only MEASURED results enter the total and its denominator. Partial
    realized-only results are counted and carried with their declared residual, never inside
    the total; every unavailable input is counted under its availability reason so the count
    always reconciles: total_input == measured + partial + sum(excluded)."""
    measured, partial, incomplete = [], [], []
    excluded: dict[str, int] = {}
    for c in contracts:
        av = c.get("availability")
        if av == Availability.MEASURED.value:
            v = _dec(c.get("value_exact"))
            if v is None:
                v = _dec(c.get("value"))
            if v is None or not v.is_finite():
                # a measured record must hold a valid finite number; an invalid one is excluded, never coerced to 0
                excluded[Availability.INVALID_VALUE.value] = excluded.get(Availability.INVALID_VALUE.value, 0) + 1
                continue
            if c.get("complete") is not True:
                # covers only the allocated legs: the unallocated share is exposed and it never counts
                # as a complete result in the total
                excluded["INCOMPLETE_ALLOCATION"] = excluded.get("INCOMPLETE_ALLOCATION", 0) + 1
                incomplete.append({"value": c.get("value"), "unallocated_pct": c.get("unallocated_pct")})
                continue
            measured.append(v)
        elif av == Availability.PARTIAL_REALIZED_ONLY.value:
            if c.get("lifecycle") in {"CLOSED_TARGETS", "CLOSED_STOP"} and c.get("complete") is not True:
                # Closed but allocation incomplete: declared, outside the denominator.
                excluded["INCOMPLETE_ALLOCATION"] = excluded.get("INCOMPLETE_ALLOCATION", 0) + 1
                incomplete.append({"value": c.get("value"), "unallocated_pct": c.get("unallocated_pct")})
            else:
                partial.append(c)
        else:
            excluded[str(av)] = excluded.get(str(av), 0) + 1
    total = None
    if measured:
        total = sum(measured, Decimal(0))
    return {
        "contract_version": CONTRACT_VERSION,
        "kind": "SUM_OF_TRADE_PRICE_RETURNS",
        "value": _qs(total),
        "value_exact": _exact(total),
        "unit": ResultUnit.PRICE_RETURN_PCT.value,
        "availability": Availability.MEASURED.value if measured else Availability.NO_RESULT.value,
        "denominator": len(measured),
        "measured_count": len(measured),
        "partial_count": len(partial),
        "partials": [{"value": c.get("value"), "residual_pct": c.get("residual_pct")} for c in partial],
        "incomplete": incomplete,
        "excluded": excluded,
        "total_input_count": len(list(contracts)),
        "scope": scope,
        "not_capital_return": True,
        "costs_included": False,
        "costs": costs_declaration(),
        "net_after_costs_label_allowed": may_label_net_after_costs(False),
        "sign": classify_sign(total).value,
    }
