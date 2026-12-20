"""Pure measurement of a replayed trade: P/L %, R, timeline, per-target outcome, MFE/MAE, durations.

Everything here is computed from engine events and candles. No model output enters, nothing is invented:
a value that cannot be measured is returned as None and shown as unavailable.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Iterable, Sequence

from capitalguard.domain.result_contract import measurement_contract

Q = Decimal("0.01")


def _d(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value).replace(",", ""))
    except Exception:  # noqa: BLE001 - malformed numbers are "unavailable", never a crash
        return None


def _t(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _ev(event: Any, key: str) -> Any:
    if isinstance(event, dict):
        return event.get({"type": "type", "timestamp": "timestamp", "price": "price"}[key]) if key in event else event.get(
            {"type": "event_type", "timestamp": "event_timestamp", "price": "price"}[key])
    return getattr(event, {"type": "event_type", "timestamp": "event_timestamp", "price": "price"}[key], None)


def _minutes(a: datetime | None, b: datetime | None) -> int | None:
    if a is None or b is None:
        return None
    return int((b - a).total_seconds() // 60)


def _str(value: Decimal | None) -> str | None:
    if value is None or not value.is_finite():
        return None   # PR A: a non-finite computed value is unavailable, never a crash
    return str(value.quantize(Q))


def _price(value: Decimal | None) -> str | None:
    """A price keeps every significant digit (PEPE 0.0000036 must not become 0.00). Prices with at most two
    decimals keep the two-decimal form used before; percentages and R values stay on _str."""
    if value is None:
        return None
    if not value.is_finite():
        return str(value)   # PR A: malformed input stays visible; the contract marks the result INVALID_VALUE
    d = value.normalize()
    if d.as_tuple().exponent >= -2:
        return str(value.quantize(Q))
    return format(d, "f")


@dataclass(frozen=True)
class Levels:
    side: str
    entry: Decimal
    stop: Decimal
    targets: tuple[Decimal, ...]
    close_pcts: tuple[Decimal, ...] | None = None   # share of the position closed at each target, only when the source states it
    market: str | None = None                       # PR A: the market the item was stated or read as, carried into the contract
    market_basis: str | None = None                 # PR A: WRITTEN / INFERRED / ASSUMED; None = legacy or unknown
    entry_levels: tuple[tuple[Decimal, Decimal], ...] | None = None  # weighted legs (price, weight fraction), when stated


def _malformed_price(value: Any) -> bool:
    """A supplied (not absent) price value that cannot be parsed: malformed, never 'missing'."""
    if value is None or value == "":
        return False
    try:
        Decimal(str(value).replace(",", ""))
        return False
    except Exception:  # noqa: BLE001 - supplied but unparseable is malformed, not missing
        return True


def measure(levels: Levels, events: Sequence[Any], candles: Iterable[Any] | None = None, *,
            window_start: datetime | None = None) -> dict:
    long = levels.side.upper() == "LONG"
    sign = Decimal(1) if long else Decimal(-1)
    risk = abs(levels.entry - levels.stop)
    evs = sorted(((str(_ev(e, "type") or "").upper(), _t(_ev(e, "timestamp")), _d(_ev(e, "price")),
                   _malformed_price(_ev(e, "price"))) for e in events),
                 key=lambda x: x[1] or datetime.max.replace(tzinfo=timezone.utc))
    entry_ev = next((e for e in evs if e[0] in {"ACTIVATED", "ENTRY", "ENTRY_HIT"}), None)
    # Weighted entry legs: supplied on Levels, or carried on the ACTIVATED/ENTRY2 event data by the
    # replay engine. Funded legs are the ones with a fill event; an unfilled leg is never assumed.
    _entry_levels = levels.entry_levels
    if not _entry_levels:
        for _e in events:
            _data = _e.get("data") or _e.get("event_data") if isinstance(_e, dict) else getattr(_e, "event_data", None)
            _raw = (_data or {}).get("entry_levels") if isinstance(_data, dict) else None
            if isinstance(_raw, list) and len(_raw) == 2:
                _parsed = tuple((_d(r.get("price")), _d(r.get("weight_pct")) / 100 if _d(r.get("weight_pct")) is not None else None)
                                for r in _raw if isinstance(r, dict))
                if len(_parsed) == 2 and all(pr and w and 0 < w <= 1 for pr, w in _parsed) and sum(w for _, w in _parsed) == 1:
                    _entry_levels = _parsed
                    break
    _entry2_ev = next((e for e in evs if e[0] == "ENTRY2"), None)
    out: dict[str, Any] = {"side": levels.side.upper(), "entry_planned": _price(levels.entry), "stop": _price(levels.stop),
                           "risk_pct": _str(risk / levels.entry * 100) if levels.entry else None}
    if entry_ev is None:
        out.update(status="NOT_ENTERED", targets=[], timeline=[], ambiguous=any(e[0] == "AMBIGUOUS" for e in evs))
        out["result_contract"] = measurement_contract(out, market=levels.market, market_basis=levels.market_basis)
        return out
    entry_time = entry_ev[1]
    # PR A: only ABSENT data (None/empty) takes the planned-level fallback, and that fallback is always
    # tagged, never presented as an observed timed price. A supplied value that is non-positive,
    # non-finite or unparseable is malformed input: INVALID_VALUE, never measured P&L/R. Only events the
    # engine actually accepts are checked; stale, duplicate or after-close events are discarded first.
    def _bad_price(p: Decimal | None) -> bool:
        return p is not None and (not p.is_finite() or p <= 0)

    # A malformed accepted entry gets no fallback and no planned tag; only a genuinely absent price does.
    entry_malformed = _bad_price(entry_ev[2]) or bool(entry_ev[3])
    invalid_price_seen = entry_malformed
    if entry_malformed:
        entry_price, planned_fallback = None, []
    elif entry_ev[2] is None:
        entry_price, planned_fallback = levels.entry, ["ENTRY"]
    else:
        entry_price, planned_fallback = entry_ev[2], []
    hits: dict[int, tuple[datetime | None, Decimal | None]] = {}
    stop_ev = None
    timeline = [{"event": "ENTRY", "time": entry_time.isoformat() if entry_time else None, "price": _price(entry_price),
                 "planned": not entry_malformed and entry_ev[2] is None, "minutes_from_start": _minutes(window_start, entry_time)}]
    after_close: list[str] = []
    closed = False
    for kind, when, price, malformed in evs:
        if kind == "ENTRY2" and _entry_levels:
            if _bad_price(price) or malformed:
                invalid_price_seen = True   # a malformed second-leg fill must not enter measured P&L/R
            elif price is None:
                planned_fallback.append("ENTRY2")
            timeline.append({"event": "ENTRY2", "time": when.isoformat() if when else None,
                             "price": None if (_bad_price(price) or malformed) else _price(
                                 price if price is not None else _entry_levels[1][0]),
                             "planned": price is None,
                             "minutes_from_entry": _minutes(entry_time, when)})
            continue
        is_tp, is_sl = kind.startswith("TP") and kind[2:].isdigit(), kind in {"SL", "SL_HIT", "STOP_LOSS"}
        if closed and (is_tp or is_sl):
            after_close.append(kind)   # P0-2: after a terminal event nothing counts (not in state, not in the accounting)
            continue
        if kind.startswith("TP") and kind[2:].isdigit() and int(kind[2:]) not in hits:
            leg_malformed = _bad_price(price) or malformed
            if leg_malformed:
                invalid_price_seen = True   # an explicitly invalid exit price must not enter measured P&L/R
                hits[int(kind[2:])] = (when, None)          # malformed leg: no price, no fallback, no planned tag
            else:
                if price is None:
                    planned_fallback.append(kind)           # absent price: the plan supplies it, tagged
                hits[int(kind[2:])] = (when, price if price is not None else levels.targets[int(kind[2:]) - 1])
            timeline.append({"event": kind, "time": when.isoformat() if when else None,
                             "price": None if leg_malformed else _price(hits[int(kind[2:])][1]),
                             "planned": price is None and not leg_malformed,
                             "minutes_from_entry": _minutes(entry_time, when)})
        elif kind in {"SL", "SL_HIT", "STOP_LOSS"} and stop_ev is None:
            leg_malformed = _bad_price(price) or malformed
            if leg_malformed:
                invalid_price_seen = True
                stop_ev = (when, None)
            else:
                if price is None:
                    planned_fallback.append("SL")
                stop_ev = (when, price if price is not None else levels.stop)
            timeline.append({"event": "SL", "time": when.isoformat() if when else None,
                             "price": None if leg_malformed else _price(stop_ev[1]),
                             "planned": price is None and not leg_malformed,
                             "minutes_from_entry": _minutes(entry_time, when)})
            closed = True
        if levels.targets and len(hits) >= len(levels.targets):
            closed = True
    out["after_close_events"] = after_close
    out["planned_price_fallback"] = planned_fallback   # legs whose price is the plan, not an observed timed price
    ambiguous = any(e[0] == "AMBIGUOUS" for e in evs)
    closed_by_targets = bool(levels.targets) and len(hits) >= len(levels.targets)
    status = "CLOSED_STOP" if stop_ev else "CLOSED_TARGETS" if closed_by_targets else "OPEN"
    close_time = stop_ev[0] if stop_ev else (max((h[0] for h in hits.values() if h[0]), default=None) if closed_by_targets else None)

    # Realized legs: only when the source states how much closes at each target (otherwise the blend would be invented).
    pnl_pct = r_mult = None
    realized_share = unallocated_share = None   # raw shares (0-1) for the contract: completeness is decided pre-rounding
    shares_invalid = False
    close_pcts = levels.close_pcts
    explicit_shares = close_pcts is not None
    if not close_pcts and len(levels.targets) == 1:
        close_pcts = (Decimal(1),)          # one target: the whole position closes there, nothing is invented
    elif not close_pcts and stop_ev and not hits:
        close_pcts = tuple(Decimal(0) for _ in levels.targets)   # stopped before any target: the whole position took the stop
    if close_pcts and len(close_pcts) == len(levels.targets):
        _tot = sum(close_pcts)
        # PR A follow-up (reviewer holds): shares state parts of ONE whole position. A total over 100%
        # is contradictory and refused (never normalized after the fact), explicit all-zero allocates
        # nothing and is refused, and up to 0.1% under 100% is tolerated source dust whose unaccounted
        # remainder stays visible in realized_pct. Only the engine's own stop-before-target fill is all-zero.
        invalid = (any(c.is_nan() or c < 0 or c > 1 for c in close_pcts)
                   or (explicit_shares and _tot == 0)
                   or (_tot != 0 and (_tot > 1 or _tot < Decimal("0.999"))))
        if invalid:
            close_pcts = None                # shares not a clean 100%: refuse to invent a blended result
            shares_invalid = True
    # Shares are unresolved only when nothing stated them AND no engine fill resolved the allocation
    # (single-target whole-position fill, stop-before-target all-zero fill).
    shares_unresolved = close_pcts is None and not shares_invalid
    # PR A (reviewer precedence): a malformed accepted price is the PRIMARY reason. Every genuinely
    # simultaneous cause is preserved, deterministically ordered; an allocation the engine already
    # resolved is never reported as unknown shares.
    if invalid_price_seen or entry_price is None or entry_price <= 0:
        out["pnl_note"] = "INVALID_PRICE"
        secondary = []
        if shares_invalid:
            secondary.append("SHARES_INVALID")
        elif shares_unresolved:
            secondary.append("SHARES_UNKNOWN")
        if not risk:
            secondary.append("NO_RISK_BASIS")
        if secondary:
            out["pnl_note_secondary"] = secondary
    elif close_pcts and len(close_pcts) == len(levels.targets) and not risk:
        # entry == stop: there is no initial risk, so R and the blended result are uncalculable -
        # a category of its own, never "unknown shares".
        out["pnl_note"] = "NO_RISK_BASIS"
    elif shares_invalid:
        out["pnl_note"] = "SHARES_INVALID"
    if close_pcts and len(close_pcts) == len(levels.targets) and risk and not invalid_price_seen and entry_price is not None and entry_price > 0:
        weights, legs = Decimal(0), []
        for n, (_when, price) in sorted(hits.items()):
            w = close_pcts[n - 1]
            legs.append((w, price)); weights += w
        if stop_ev and weights < 1:
            legs.append((Decimal(1) - weights, stop_ev[1])); weights = Decimal(1)
        realized_share = weights   # PR A: share of the original position actually closed (targets, then the stop top-up)
        if status != "OPEN" or weights > 0:
            if _entry_levels:
                # Per-leg accounting on planned capital: each funded leg carries its stated weight,
                # target/stop shares close that fraction of every funded leg, and an unfilled leg
                # contributes nothing (its weight stays residual, never assumed filled). Each leg's
                # return is measured from its RECORDED fill price (the ACTIVATED/ENTRY2 event
                # price — a gap fill at 98 is not the planned 100), never from the planned leg
                # price; only an absent event price falls back to the plan, tagged above.
                _leg2_fill = (_entry2_ev[2] if _entry2_ev and _entry2_ev[2] is not None
                              else _entry_levels[1][0])
                funded = [(entry_price, _entry_levels[0][1])] + (
                    [(_leg2_fill, _entry_levels[1][1])] if _entry2_ev else [])
                funded_share = sum(w for _, w in funded)
                pnl_pct = sum(leg_w * w * sign * (p - leg_price) / leg_price * 100
                              for leg_price, leg_w in funded for w, p in legs)
                planned_risk_pct = sum(w * abs(price - levels.stop) / price * 100 for price, w in _entry_levels)
                r_mult = pnl_pct / planned_risk_pct if planned_risk_pct else None
                realized_share = funded_share * weights
                entry_price = sum(price * w for price, w in funded) / funded_share
                out["entry_levels"] = [
                    {"price": _price(price), "weight_pct": _str(w * 100),
                     "filled": index < len(funded),
                     "fill_price": _price(funded[index][0]) if index < len(funded) else None}
                    for index, (price, w) in enumerate(_entry_levels)]
                out["funded_pct"] = _str(funded_share * 100)
            else:
                pnl_pct = sum(w * sign * (p - entry_price) / entry_price * 100 for w, p in legs)
                r_mult = sum(w * sign * (p - entry_price) / risk for w, p in legs)
            # PR A: a partial result declares its residual; a closed position has none. Weights can
            # never exceed 100% (over-total shares are refused above), so the same realized_share feeds
            # the legs, the percentage and the residual: calculation and presentation cannot diverge.
            unallocated_share = Decimal(1) - realized_share
            residual_share = unallocated_share if (status == "OPEN" or _entry_levels) else Decimal(0)
            out["realized_pct"] = _str(realized_share * 100)
            out["residual_pct"] = _str(residual_share * 100)
            # The share of the original position the allocation never accounts for (0 when stop-filled).
            out["unallocated_pct"] = _str(unallocated_share * 100)
            if status == "OPEN":
                out["pnl_note"] = "REALIZED_PART_ONLY"
    first_tp_min = min((_minutes(entry_time, h[0]) for h in hits.values() if h[0]), default=None)
    ep_ok = entry_price is not None and entry_price.is_finite() and entry_price > 0  # PR A: malformed entry blocks derived math
    planned_rr = (abs(levels.targets[-1] - entry_price) / risk) if (levels.targets and risk and ep_ok) else None
    out.update(status=status, entry_price=_price(entry_price), pnl_pct=_str(pnl_pct), r_multiple=_str(r_mult),
               planned_rr=_str(planned_rr), time_to_first_target_min=first_tp_min,
               ambiguity_count=sum(1 for e in evs if e[0] == "AMBIGUOUS"),
               ambiguous=ambiguous, timeline=timeline, close_time=close_time.isoformat() if close_time else None,
               duration_min=_minutes(entry_time, close_time),
               time_to_entry_min=_minutes(window_start, entry_time),
               targets=[{"n": i + 1, "level": _price(level),
                         "planned_pct": _str(sign * (level - entry_price) / entry_price * 100) if ep_ok else None,
                         "planned_r": _str(sign * (level - entry_price) / risk) if risk and ep_ok else None,
                         "hit": (i + 1) in hits, "time": hits[i + 1][0].isoformat() if (i + 1) in hits and hits[i + 1][0] else None,
                         "minutes_from_entry": _minutes(entry_time, hits[i + 1][0]) if (i + 1) in hits else None}
                        for i, level in enumerate(levels.targets)])

    # MFE / MAE from the candles between entry and close (or the last candle when still open).
    mfe = mae = None
    mfe_t = mae_t = None
    used = 0
    for c in sorted(candles or [], key=lambda c: c.open_time):
        if entry_time and c.open_time < entry_time.replace(second=0, microsecond=0):
            continue
        if close_time and c.open_time > close_time:
            break
        used += 1
        fav = (c.high if long else c.low)
        adv = (c.low if long else c.high)
        f, a = sign * (fav - entry_price), sign * (entry_price - adv)
        if mfe is None or f > mfe:
            mfe, mfe_t = f, c.open_time
        if mae is None or a > mae:
            mae, mae_t = a, c.open_time
    if used and ep_ok:
        mfe, mae = max(mfe, Decimal(0)), max(mae, Decimal(0))
        out.update(mfe_pct=_str(mfe / entry_price * 100), mae_pct=_str(mae / entry_price * 100),
                   mfe_r=_str(mfe / risk) if risk else None, mae_r=_str(mae / risk) if risk else None,
                   mfe_time=mfe_t.isoformat(), mae_time=mae_t.isoformat(), candles_used=used)
    else:
        out.update(mfe_pct=None, mae_pct=None, mfe_r=None, mae_r=None, candles_used=used)
    # PR A: sign, completeness and R status are decided on the raw unrounded values, never on the
    # rounded display strings, so a sub-rounding residual can never pass as complete.
    out["result_contract"] = measurement_contract(out, raw_pnl=pnl_pct, raw_r=r_mult,
                                                  raw_realized=realized_share, raw_unallocated=unallocated_share,
                                                  market=levels.market, market_basis=levels.market_basis)
    return out


def claim_from_stated(closed_result: dict | None, stop_loss: Any = None) -> dict | None:
    """What the source itself said about the finished trade, from the stored closed-result label. None = nothing stated.

    Readings made, all unambiguous: stated exit price equals the stop -> STOP; stated result negative (exit not the stop)
    -> LOSS; stated result positive -> PROFIT. Anything else is not a comparable claim."""
    if not closed_result:
        return None
    pct, exit_price, stop = _d(closed_result.get("stated_result_pct")), _d(closed_result.get("exit_price")), _d(stop_loss)
    if exit_price is not None and stop is not None and exit_price == stop:
        return {"final": "STOP", "stated_pct": _str(pct)}
    if pct is not None and pct < 0:
        return {"final": "LOSS", "stated_pct": _str(pct)}
    if pct is not None and pct > 0:
        return {"final": "PROFIT", "stated_pct": _str(pct)}
    return {"final": None, "stated_pct": _str(pct)}


def claim_verdict(claim: dict | None, measurement: dict | None, caveats: Sequence[str] = ()) -> tuple[str, str]:
    """Source claim vs engine measurement. Returns (AGREE | DIFFER | UNVERIFIABLE, reason code). Never a judgement of the source.
    Any data caveat (partial coverage, entry/activation risk, unverifiable order) makes the verdict UNVERIFIABLE:
    missing candles would otherwise produce a false DIFFER."""
    if claim and claim.get("final") is None and claim.get("stated_pct") is not None:
        return "UNVERIFIABLE", "STATED_NOT_COMPARABLE"
    if not claim or claim.get("final") not in {"STOP", "TARGETS", "OPEN", "PROFIT", "LOSS"}:
        return "UNVERIFIABLE", "NO_STATED_RESULT"
    if not measurement:
        return "UNVERIFIABLE", "NO_MEASUREMENT"
    if "PARTIAL_COVERAGE" in caveats:
        return "UNVERIFIABLE", "PARTIAL_COVERAGE"
    if caveats:
        return "UNVERIFIABLE", "ENTRY_UNCERTAIN"
    if measurement.get("ambiguous"):
        return "UNVERIFIABLE", "AMBIGUOUS_ORDER"
    status = measurement.get("status")
    if status == "NOT_ENTERED":
        return "DIFFER", "ENTRY_NOT_REACHED"
    if claim["final"] == "PROFIT":
        pnl = _d(measurement.get("pnl_pct"))
        if pnl is None:
            return "UNVERIFIABLE", "NO_MEASUREMENT"
        if pnl > 0:
            return "AGREE", "SAME_DIRECTION_PART" if status == "OPEN" else "SAME_DIRECTION"
        return "DIFFER", "CLAIM_PROFIT_MEASURED_ZERO" if pnl == 0 else "CLAIM_PROFIT_MEASURED_LOSS"
    if claim["final"] == "LOSS":
        if status == "CLOSED_STOP":
            return "AGREE", "SAME_DIRECTION_LOSS"
        if status == "CLOSED_TARGETS":
            return "DIFFER", "CLAIM_LOSS_MEASURED_TARGETS"
        return "UNVERIFIABLE", "LOSS_VS_OPEN"
    measured = {"CLOSED_STOP": "STOP", "CLOSED_TARGETS": "TARGETS", "OPEN": "OPEN"}.get(status)
    if measured != claim["final"]:
        return "DIFFER", f"CLAIM_{claim['final']}_MEASURED_{measured}"
    hit = sum(1 for t in measurement.get("targets") or [] if t.get("hit"))
    if claim.get("targets_hit") is not None and int(claim["targets_hit"]) != hit:
        return "DIFFER", "TARGET_COUNT"
    return "AGREE", "SAME_OUTCOME"
