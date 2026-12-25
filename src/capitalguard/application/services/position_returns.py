"""D2 option A (owner 57319353): weighted return on an actual exits record, kept apart from the last-exit return,
price return apart from margin return. Pure functions, no I/O. A position without an exits record is LEGACY_NO_EXITS:
its stored percentage is never relabelled as weighted."""
from __future__ import annotations

from decimal import Decimal, ROUND_HALF_EVEN, localcontext
from typing import Any, Optional, Sequence

from capitalguard.domain.financial_metrics import price_return_pct as _canonical_price_return_pct

LEGACY = "LEGACY_NO_EXITS"
WEIGHTED = "WEIGHTED_EXITS"
INCOMPLETE = "EXITS_INCOMPLETE"
NATIVE_RETURN_QUANTUM = Decimal('0.0001')  # same persisted precision as follower price returns


def quantize_native_return(value: Decimal) -> Decimal:
    """Fixed native ledger scale; use the same rounding at write and read."""
    with localcontext() as ctx:
        ctx.prec = 32  # numeric(20,8) price pairs plus four result decimals
        return value.quantize(NATIVE_RETURN_QUANTUM, rounding=ROUND_HALF_EVEN)



def _d(v: Any) -> Optional[Decimal]:
    try:
        d = Decimal(str(v))
    except Exception:
        return None
    return d if d.is_finite() else None


def price_return_pct(entry: Any, exit_price: Any, side: str) -> Optional[Decimal]:
    """Ledger prices use the canonical strict price-return contract."""
    return _canonical_price_return_pct(entry, exit_price, side, strict=True)


def position_result(entry: Any, side: str, exits: Optional[Sequence[dict]], leverage: Any = None) -> dict:
    """exits: [{"price":..., "pct":...}] where pct is the share of the ORIGINAL position closed there (0..100)."""
    if not exits:
        return {"basis": LEGACY, "weighted_price_return_pct": None, "last_exit_price_return_pct": None}
    rows = []
    for ex in exits:
        p, w = _d(ex.get("price")), _d(ex.get("pct"))
        if p is None or w is None or w <= 0 or price_return_pct(entry, p, side) is None:
            return {"basis": INCOMPLETE, "weighted_price_return_pct": None, "last_exit_price_return_pct": None}
        rows.append((p, w))
    total = sum(w for _, w in rows)
    last = price_return_pct(entry, rows[-1][0], side)
    # F-19 (owner): "weighted" only for complete exits. Incomplete exits are
    # unresolved outside any weighted summary/denominator; the last-exit return
    # is carried separately and labeled, never as the position result.
    if total > 100 or abs(total - Decimal(100)) >= Decimal("0.05"):
        return {"basis": INCOMPLETE, "closed_pct": total, "open_pct": Decimal(100) - total,
                "weighted_price_return_pct": None, "last_exit_price_return_pct": last,
                "last_exit_basis": "LAST_EXIT_ONLY", "denominator_eligible": False,
                "disclosure_ar": "مخارج غير مكتملة — خارج الملخص الموزون والمقام؛ آخر خروج موسوم منفصل"}
    weighted = sum(price_return_pct(entry, p, side) * w for p, w in rows) / Decimal(100)
    lev = _d(leverage)
    return {"basis": WEIGHTED, "closed_pct": total, "open_pct": Decimal(100) - total,
            "weighted_price_return_pct": weighted, "last_exit_price_return_pct": last,
            "last_exit_basis": "LAST_EXIT_ONLY", "denominator_eligible": True,
            "weighted_margin_return_pct": weighted * lev if lev and lev > 0 else None}


def exits_ledger_open_pct(result: dict) -> Optional[Decimal]:
    """Open share of a RUNNING exits ledger, or None when the ledger itself
    is not trustworthy. Distinct from the official result: a partial ledger
    (basis INCOMPLETE, F-19) is still an exact record of what closed and
    what remains open, so lifecycle writers may validate/advance it — they
    just may not call its return weighted or put it in a denominator.
    Malformed rows and over-100 totals are not a ledger at all."""
    if not isinstance(result, dict):
        return None
    closed, open_pct = result.get("closed_pct"), result.get("open_pct")
    if not isinstance(closed, Decimal) or not isinstance(open_pct, Decimal):
        return None
    if result.get("basis") == WEIGHTED:
        return open_pct
    if (result.get("basis") == INCOMPLETE and Decimal(0) < closed < Decimal(100)
            and open_pct == Decimal(100) - closed
            and result.get("last_exit_price_return_pct") is not None):
        return open_pct
    return None


_PARTIAL_PREFIXES = ("MANUAL_PARTIAL_CLOSE", "SOURCE_PARTIAL")


def _is_partial(event_type: str) -> bool:
    t = str(event_type or "")
    return t in _PARTIAL_PREFIXES or (t.startswith("TP") and t.endswith("_HIT"))


def exits_from_events(events: Sequence[Any], final_price: Any, final_pct: Any) -> list[dict]:
    """Recorded partial exits (price + share) in time order, then the final exit that takes `final_pct`."""
    rows = []
    for e in sorted(events or [], key=lambda e: (getattr(e, "event_timestamp", None) is None, str(getattr(e, "event_timestamp", None) or ""), getattr(e, "id", 0) or 0)):
        if not _is_partial(getattr(e, "event_type", "")):
            continue
        data = getattr(e, "event_data", None) or {}
        pct = data.get("lifecycle_close_percent", data.get("amount"))
        if data.get("mode") in ("NATIVE_BREAKOUT", "NATIVE_LIMIT"):
            pct = data.get("original_close_percent", pct)
        rows.append({"price": data.get("price"), "pct": pct})
    rows.append({"price": final_price, "pct": final_pct})
    return rows


def close_fields_from_exits(entry: Any, side: str, exits: Sequence[dict]) -> dict:
    """Stored close fields from an already-built exits ledger (the
    shared settlement builder's output), with the same weighted /
    incomplete contract as close_fields."""
    # A zero-share row is not an exit: a 100% partial followed by a final
    # close of the remaining 0% is a complete ledger, not incomplete exits.
    rows = [r for r in (exits or []) if _d(r.get("pct")) != Decimal(0)]
    res = position_result(entry, side, rows)
    ok = res["basis"] == WEIGHTED and abs(Decimal(res["closed_pct"]) - Decimal(100)) < Decimal("0.05")
    last = res.get("last_exit_price_return_pct")
    q = lambda v: None if v is None else v.quantize(Decimal("0.0001"))
    if ok:
        return {"pnl_percentage": q(res["weighted_price_return_pct"]), "last_exit_pnl_percentage": q(last), "pnl_basis": WEIGHTED}
    # Incomplete exits store no official pnl (never the last-exit/current value
    # relabeled); last exit is stored under its own labeled field only.
    return {"pnl_percentage": None, "last_exit_pnl_percentage": q(last), "pnl_basis": INCOMPLETE}


def close_fields(entry: Any, side: str, events: Sequence[Any], final_price: Any, final_pct: Any,
                 current_pnl: Any = None) -> dict:
    """Fields to store when a UserTrade closes. If the exits record is not exactly the whole position, the old
    behaviour is kept untouched and the basis says so: nothing is guessed."""
    return close_fields_from_exits(
        entry, side, exits_from_events(events, final_price, final_pct))


def recorded_recommendation_result(recommendation: Any) -> tuple[bool, Optional[Decimal]]:
    """Read the result of the persisted cohort, not the mode of a possibly missing event.

    The flag distinguishes a legacy row from a native row with incomplete
    accounting. Only the former may use the existing legacy result path.
    """
    kind = getattr(recommendation, 'native_order_kind', None)
    revision = getattr(recommendation, 'native_acceptance_revision', None)
    if kind is None and revision is None:
        return False, None
    if kind not in ('BREAKOUT', 'LIMIT', 'PLAN') or not isinstance(revision, str) or not revision:
        return True, None
    events = getattr(recommendation, 'events', None) or ()
    closes = [getattr(e, 'event_data', None) for e in events if getattr(e, 'event_type', None) == 'FINAL_CLOSE']
    if len(closes) != 1 or not isinstance(closes[0], dict):
        return True, None
    close = closes[0]
    if (close.get('mode') != f'NATIVE_{kind}' or close.get('revision') != revision
            or close.get('result_basis') != WEIGHTED):
        return True, None
    raw = close.get('weighted_price_return_pct')
    # This writer serializes exact decimal text. Recommendation entry/exit
    # are numeric(20,8), so even min entry to max exit at a full allocation
    # is below 1e22 percent. Reject values outside that domain before UI
    # floats, leveraged display, summation, or ranking can consume them.
    weighted = _d(raw) if isinstance(raw, str) else None
    if (weighted is None or weighted.copy_abs() >= Decimal('1e22')
            or weighted != quantize_native_return(weighted)):
        return True, None
    return True, weighted


def active_partial_realized(rec: Any) -> Optional[dict]:
    """Realized price return ON THE TOTAL position from recorded partial exits.

    The one Core calculation behind the channel face's partial line
    (``Realized on total``) and its closed share. Reads only recorded
    ``PARTIAL`` events: scalar rows carry ``price`` + ``lifecycle_close_percent``
    (share of the original position) measured against the effective entry;
    plan rows are provable from the recorded actual ``entry_basis`` and
    ``funded_share`` even when only one entry leg filled. Anything
    malformed or inconsistent with the recorded remaining size returns
    ``None`` (unproven) — the
    presenter then shows no realized number rather than inventing one.
    """
    events = getattr(rec, "events", None) or ()
    partials = [e for e in events if getattr(e, "event_type", None) == "PARTIAL"]
    if not partials:
        return None
    side = getattr(rec, "side", None)
    side = getattr(side, "value", side)
    from capitalguard.domain.financial_metrics import effective_entry

    entry = effective_entry(rec)
    closed = Decimal(0)
    realized = Decimal(0)
    funded_share = None
    plan_exits = []
    plan_fills = None
    for event in partials:
        data = getattr(event, "event_data", None)
        if not isinstance(data, dict):
            return None
        price = _d(data.get("price"))
        if data.get("mode") == "NATIVE_PLAN":
            effect = data.get("plan_effect")
            share = _d(effect.get("close_share")) if isinstance(effect, dict) else None
            funded = _d(data.get("funded_share"))
            if funded is None or not (Decimal(0) < funded <= Decimal(100)):
                return None
            if funded_share is not None and funded_share != funded:
                return None
            funded_share = funded
            fills = data.get("entry_fills")
            if isinstance(fills, list) and fills:
                try:
                    parsed = [(row[0], row[1]) for row in fills]
                except (IndexError, TypeError):
                    return None
                if plan_fills is not None and plan_fills != parsed:
                    return None
                plan_fills = parsed
            if price is None or share is None or not (Decimal(0) < share <= Decimal(100)):
                return None
            plan_exits.append((price, share))
            closed += share
            continue
        share = _d(data.get("lifecycle_close_percent"))
        if price is None or share is None or not (Decimal(0) < share <= Decimal(100)):
            return None
        leg_return = price_return_pct(entry, price, side)
        if leg_return is None:
            return None
        closed += share
        realized += leg_return * share / Decimal(100)
    if plan_exits:
        if plan_fills is None:
            # Reconstruct filled legs from recorded FILL effects + terms;
            # without them the per-leg result is unproven, never averaged.
            terms = getattr(rec, "entry_plan_terms", None)
            legs = terms.get("legs") if isinstance(terms, dict) else None
            plan_fills = []
            if not legs:
                plan_fills = None
            for event in (events if legs else ()):
                data = getattr(event, "event_data", None)
                effect = data.get("plan_effect") if isinstance(data, dict) else None
                if isinstance(effect, dict) and effect.get("kind") == "FILL":
                    index = effect.get("leg")
                    if type(index) is not int or not 0 <= index < len(legs):
                        return None
                    plan_fills.append((effect.get("price"), legs[index].get("weight")))
            if not plan_fills:
                # Legacy recorded rows (pre per-leg accounting) carry only
                # the funded average basis; respect their recorded basis.
                basis_entry = None
                for event in partials:
                    data = getattr(event, "event_data", None)
                    if isinstance(data, dict) and data.get("mode") == "NATIVE_PLAN":
                        basis_entry = _d(data.get("entry_basis"))
                if basis_entry is None or funded_share is None:
                    return None
                realized += sum(
                    (price_return_pct(basis_entry, price, side) or Decimal(0))
                    * share / Decimal(100) * funded_share / Decimal(100)
                    for price, share in plan_exits)
                plan_exits = []
        if plan_exits:
            from capitalguard.domain.entry_plan import plan_planned_return_pct
            planned = plan_planned_return_pct(plan_fills, plan_exits, str(side))
            if planned is None:
                return None
            realized += planned
    if closed <= 0 or closed > Decimal(100):
        return None
    remaining = _d(getattr(rec, "open_size_percent", None))
    if remaining is not None and abs((Decimal(100) - closed) - remaining) > Decimal("0.05"):
        return None
    out = {"closed_share": closed, "realized_on_total_pct": realized,
           "result_capital_basis": "PLANNED"}
    if funded_share is not None:
        out["funded_share"] = funded_share
        out["unfunded_share"] = Decimal(100) - funded_share
    return out
