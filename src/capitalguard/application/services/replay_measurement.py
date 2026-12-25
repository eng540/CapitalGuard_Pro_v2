"""Pure measurement of a replayed trade: P/L %, R, timeline, per-target outcome, MFE/MAE, durations.

Everything here is computed from engine events and candles. No model output enters, nothing is invented:
a value that cannot be measured is returned as None and shown as unavailable.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Iterable, Sequence

from capitalguard.domain.data_contract import (
    EntryLevel, ShareSource, TargetLevel, axes_model, classify_entry_weights,
    classify_shares, equal_split_scenario_shares,
)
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
    close_pcts: tuple[Decimal | None, ...] | None = None  # share (fraction) bound to each target; None entry = unknown, never 0
    market: str | None = None                       # PR A: the market the item was stated or read as, carried into the contract
    market_basis: str | None = None                 # PR A: WRITTEN / INFERRED / ASSUMED; None = legacy or unknown
    shares_conflicting: bool = False                # binding conflicted in evidence: money blocked even if values sum to 100
    entry_weights_conflicting: bool = False
    entry_levels: tuple[tuple[Decimal, Decimal | None], ...] | None = None  # N entry levels (price, weight fraction|None=unknown)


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
    entry_idx = next((i for i, e in enumerate(evs) if e[0] in {"ACTIVATED", "ENTRY", "ENTRY_HIT"}), None)
    entry_ev = evs[entry_idx] if entry_idx is not None else None
    # Entry levels (N, no limit): supplied on Levels, or carried on event data by the replay
    # engine. A weight may be None (unknown): the path still runs per level, money unresolved.
    _entry_levels = levels.entry_levels
    # Structured-review weight conflict travels on the activation events
    # (saved by G5, carried by G6): activations stay, official money blocks.
    _weights_conflicting = bool(levels.entry_weights_conflicting) or any(
        isinstance((_e.get("data") or _e.get("event_data")) if isinstance(_e, dict)
                   else getattr(_e, "event_data", None), dict)
        and ((_e.get("data") or _e.get("event_data")) if isinstance(_e, dict)
             else getattr(_e, "event_data", None)).get("entry_weights_conflicting")
        for _e in events)
    if not _entry_levels:
        for _e in events:
            _data = _e.get("data") or _e.get("event_data") if isinstance(_e, dict) else getattr(_e, "event_data", None)
            _raw = (_data or {}).get("entry_levels") if isinstance(_data, dict) else None
            if isinstance(_raw, list) and len(_raw) >= 2:
                _parsed = tuple((_d(r.get("price")),
                                 _d(r.get("weight_pct")) / 100 if _d(r.get("weight_pct")) is not None else None)
                                for r in _raw if isinstance(r, dict))
                if len(_parsed) == len(_raw) and all(pr and pr > 0 for pr, _w in _parsed):
                    _entry_levels = _parsed
                    break
    # Stop-side safety: a stop on the wrong side of entry has no risk basis; R is
    # never computed from an absolute distance across the wrong side.
    stop_wrong_side = (levels.stop >= levels.entry) if long else (levels.stop <= levels.entry)
    out: dict[str, Any] = {"side": levels.side.upper(), "entry_planned": _price(levels.entry), "stop": _price(levels.stop),
                           "risk_pct": _str(risk / levels.entry * 100) if levels.entry and not stop_wrong_side else None,
                           "stop_wrong_side": stop_wrong_side}
    # Temporal guard at the measurement boundary (not only in candle replay): a target
    # touched before activation is ignored for a single entry; a stop touched before
    # activation invalidates the plan — no later entry resurrects it.
    pre_entry = evs[:entry_idx] if entry_idx is not None else evs
    pre_targets = [e[0] for e in pre_entry if e[0].startswith("TP") and e[0][2:].isascii() and e[0][2:].isdigit()]
    pre_stop = any(e[0] in {"SL", "SL_HIT", "STOP_LOSS"} for e in pre_entry)
    if entry_ev is None or pre_stop:
        status = "INVALIDATED_PRE_ENTRY" if pre_stop else "NOT_ENTERED"
        out.update(status=status, targets=[{"n": i + 1, "level": _price(t), "hit": False, "time": None,
                                            "minutes_from_entry": None, "planned_pct": None, "planned_r": None}
                                           for i, t in enumerate(levels.targets)],
                   timeline=[], ambiguous=any(e[0] == "AMBIGUOUS" for e in evs),
                   pre_entry_target_events=pre_targets, residual_pct=None, unallocated_pct=None)
        if pre_stop:
            out["pnl_note"] = "STOP_BEFORE_ENTRY"
        out["result_contract"] = measurement_contract(out, market=levels.market, market_basis=levels.market_basis)
        return out
    entry_time = entry_ev[1]
    def _bad_price(p: Decimal | None) -> bool:
        return p is not None and (not p.is_finite() or p <= 0)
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
    entry_fills: dict[int, tuple[datetime | None, Decimal | None]] = {1: (entry_time, entry_price)}
    for kind, when, price, malformed in evs[entry_idx + 1:]:
        if kind.startswith("ENTRY") and kind[5:].isascii() and kind[5:].isdigit() and int(kind[5:]) >= 2 and _entry_levels:
            n = int(kind[5:])
            if n > len(_entry_levels) or n in entry_fills:
                continue
            if _bad_price(price) or malformed:
                invalid_price_seen = True
                entry_fills[n] = (when, None)
            elif price is None:
                planned_fallback.append(kind)
                entry_fills[n] = (when, _entry_levels[n - 1][0])
            else:
                entry_fills[n] = (when, price)
            timeline.append({"event": kind, "time": when.isoformat() if when else None,
                             "price": _price(entry_fills[n][1]),
                             "planned": price is None and not (_bad_price(price) or malformed),
                             "minutes_from_entry": _minutes(entry_time, when)})
            continue
        is_tp, is_sl = kind.startswith("TP") and kind[2:].isascii() and kind[2:].isdigit(), kind in {"SL", "SL_HIT", "STOP_LOSS"}
        if closed and (is_tp or is_sl):
            after_close.append(kind)
            continue
        if is_tp and int(kind[2:]) not in hits and 1 <= int(kind[2:]) <= len(levels.targets):
            leg_malformed = _bad_price(price) or malformed
            if leg_malformed:
                invalid_price_seen = True
                hits[int(kind[2:])] = (when, None)
            else:
                if price is None:
                    planned_fallback.append(kind)
                hits[int(kind[2:])] = (when, price if price is not None else levels.targets[int(kind[2:]) - 1])
            timeline.append({"event": kind, "time": when.isoformat() if when else None,
                             "price": None if leg_malformed else _price(hits[int(kind[2:])][1]),
                             "planned": price is None and not leg_malformed,
                             "minutes_from_entry": _minutes(entry_time, when)})
        elif is_sl and stop_ev is None:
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
    out["pre_entry_target_events"] = pre_targets  # ignored, named — never counted as hits
    out["planned_price_fallback"] = planned_fallback
    ambiguous = any(e[0] == "AMBIGUOUS" for e in evs[entry_idx:])
    closed_by_targets = bool(levels.targets) and len(hits) >= len(levels.targets)
    status = ("CLOSED_STOP" if stop_ev else "CLOSED_TARGETS" if closed_by_targets
              else "CLOSED_UNVERIFIABLE" if ambiguous else "OPEN")
    close_time = stop_ev[0] if stop_ev else (max((h[0] for h in hits.values() if h[0]), default=None) if closed_by_targets else None)

    # Stage-1 share/entry semantics: classification decides money only; the path
    # (lifecycle + hits above) has already run regardless of allocation.
    pnl_pct = r_mult = None
    realized_share = unallocated_share = None
    raw_close = levels.close_pcts
    if raw_close is not None and len(raw_close) != len(levels.targets):
        raw_close = tuple(list(raw_close) + [None] * len(levels.targets))[:len(levels.targets)]
    target_levels = [TargetLevel(i + 1, levels.targets[i],
                                 (raw_close[i] * 100 if raw_close and raw_close[i] is not None else None),
                                 ShareSource.STATED if raw_close and raw_close[i] is not None else ShareSource.UNKNOWN)
                     for i in range(len(levels.targets))]
    if levels.shares_conflicting:
        target_levels = [TargetLevel(t.n, t.price, t.share_pct,
                                     ShareSource.CONFLICTING if t.share_pct is not None else t.share_source)
                         for t in target_levels]
    shares_axis = classify_shares(target_levels)
    # Engine-resolved allocations (nothing invented): one target closes the whole
    # position; a stop before any target closes the whole position.
    engine_fill = None
    if shares_axis["status"] == "UNKNOWN" and stop_ev and not hits and len(levels.targets) >= 1:
        engine_fill = tuple(Decimal(0) for _ in levels.targets)
    close_pcts = None
    if shares_axis["status"] in {"COMPLETE", "PARTIAL_DECLARED"}:
        close_pcts = tuple(c for c in raw_close)
    elif shares_axis["status"] == "SINGLE_TARGET":
        close_pcts = (Decimal(1),) if levels.targets else ()
    elif engine_fill is not None:
        close_pcts = engine_fill
    shares_invalid = shares_axis["status"] in {"OVER_100", "INCOMPLETE_BINDING", "CONFLICTING"}
    shares_unresolved = shares_axis["status"] == "UNKNOWN" and engine_fill is None
    entry_axis = classify_entry_weights([
        EntryLevel(i + 1, price, (w * 100 if w is not None else None),
                   ShareSource.STATED if w is not None else ShareSource.UNKNOWN)
        for i, (price, w) in enumerate(_entry_levels)]) if _entry_levels else None
    if _weights_conflicting and entry_axis is not None:
        entry_axis = {**entry_axis, "status": "CONFLICTING", "money_blocked": True, "return_unresolved": True}
    entry_money_ok = entry_axis is None or not entry_axis["money_blocked"]
    if invalid_price_seen or entry_price is None or entry_price <= 0:
        out["pnl_note"] = "INVALID_PRICE"
        secondary = []
        if shares_invalid:
            secondary.append("SHARES_INVALID")
        elif shares_unresolved:
            secondary.append("SHARES_UNKNOWN")
        if not entry_money_ok:
            secondary.append("ENTRY_WEIGHTS_UNRESOLVED")
        if not risk or stop_wrong_side:
            secondary.append("NO_RISK_BASIS")
        if secondary:
            out["pnl_note_secondary"] = secondary
    elif shares_invalid:
        out["pnl_note"] = "SHARES_INVALID"
    elif not entry_money_ok:
        out["pnl_note"] = "ENTRY_WEIGHTS_INVALID" if entry_axis["status"] in {"OVER_100", "CONFLICTING"} else "ENTRY_WEIGHTS_UNRESOLVED"
    elif close_pcts is not None and (not risk or stop_wrong_side):
        out["pnl_note"] = "NO_RISK_BASIS"
    def _legs_for(pcts):
        weights, legs = Decimal(0), []
        for n, (_when, price) in sorted(hits.items()):
            w = pcts[n - 1]
            legs.append((w, price)); weights += w
        if stop_ev and weights < 1:
            # The stop closes whatever remains of the position (unhit stated
            # shares plus any declared unallocated remainder).
            legs.append((Decimal(1) - weights, stop_ev[1])); weights = Decimal(1)
        return weights, legs
    def _money_for(pcts):
        """(pnl_pct, r, realized_share, funded_share) on planned capital, or Nones."""
        weights, legs = _legs_for(pcts)
        if status == "OPEN" and weights == 0:
            return None, None, weights, None
        if _entry_levels and entry_money_ok:
            funded = [(entry_fills[i + 1][1], w) for i, (_pr, w) in enumerate(_entry_levels)
                      if i + 1 in entry_fills and entry_fills[i + 1][1] is not None]
            funded_share = sum(w for _fp, w in funded)
            # One governing per-leg planned-capital calculator, shared with
            # the live plan writer (weights here are fractions).
            from capitalguard.domain.entry_plan import plan_planned_return_pct
            pnl = plan_planned_return_pct(
                [(leg_price, leg_w * 100) for leg_price, leg_w in funded],
                [(p, w * 100) for w, p in legs],
                'LONG' if sign > 0 else 'SHORT')
            planned_risk_pct = sum(w * abs(price - levels.stop) / price * 100
                                   for price, w in _entry_levels if w is not None)
            r = pnl / planned_risk_pct if pnl is not None and planned_risk_pct and not stop_wrong_side else None
            return pnl, r, funded_share * weights, funded_share
        if _entry_levels and not entry_money_ok:
            return None, None, None, None
        pnl = sum(w * sign * (p - entry_price) / entry_price * 100 for w, p in legs)
        r = sum(w * sign * (p - entry_price) / risk for w, p in legs) if risk and not stop_wrong_side else None
        return pnl, r, weights, Decimal(1)
    if close_pcts is not None and risk and not stop_wrong_side and not invalid_price_seen and entry_price is not None and entry_price > 0:
        pnl_pct, r_mult, realized_share, funded_share = _money_for(close_pcts)
        if _entry_levels:
            out["entry_levels"] = [
                {"n": i + 1, "price": _price(price),
                 "weight_pct": _str(w * 100) if w is not None else None,
                 "weight_source": "STATED" if w is not None else "UNKNOWN",
                 "filled": i + 1 in entry_fills,
                 "fill_price": _price(entry_fills[i + 1][1]) if i + 1 in entry_fills else None,
                 "activation_time": entry_fills[i + 1][0].isoformat() if i + 1 in entry_fills and entry_fills[i + 1][0] else None}
                for i, (price, w) in enumerate(_entry_levels)]
            if funded_share is not None:
                out["funded_pct"] = _str(funded_share * 100)
                if entry_money_ok and funded_share > 0:
                    entry_price = sum(entry_fills[i + 1][1] * w for i, (_pr, w) in enumerate(_entry_levels)
                                      if i + 1 in entry_fills and entry_fills[i + 1][1] is not None) / funded_share
        if realized_share is not None:
            unallocated_share = Decimal(1) - realized_share
            residual_share = unallocated_share if (
                status in {"OPEN", "CLOSED_UNVERIFIABLE"} or _entry_levels or unallocated_share > 0) else Decimal(0)
            out["realized_pct"] = _str(realized_share * 100)
            out["residual_pct"] = _str(residual_share * 100)
            out["unallocated_pct"] = _str(unallocated_share * 100)
            if status in {"OPEN", "CLOSED_UNVERIFIABLE"} and pnl_pct is not None:
                out["pnl_note"] = "REALIZED_PART_ONLY"
    # Residual/unallocated never disappear, even when money is blocked.
    if not entry_money_ok:
        out["residual_pct"] = out["unallocated_pct"] = None  # unknown weights: remainder is unknown, not zero
    out.setdefault("residual_pct", shares_axis["residual_pct"])
    out.setdefault("unallocated_pct", shares_axis["unallocated_pct"])
    out.setdefault("realized_pct", None)
    if _entry_levels and "entry_levels" not in out:
        out["entry_levels"] = [
            {"n": i + 1, "price": _price(price), "weight_pct": _str(w * 100) if w is not None else None,
             "weight_source": "STATED" if w is not None else "UNKNOWN",
             "filled": i + 1 in entry_fills,
             "fill_price": _price(entry_fills[i + 1][1]) if i + 1 in entry_fills else None,
             "activation_time": entry_fills[i + 1][0].isoformat() if i + 1 in entry_fills and entry_fills[i + 1][0] else None}
            for i, (price, w) in enumerate(_entry_levels)]
    if _entry_levels:
        out["activations"] = [{"n": n, "time": t.isoformat() if t else None, "price": _price(pr)}
                              for n, (t, pr) in sorted(entry_fills.items())]
    # Equal split: separate labeled scenario only, outside official result/denominator.
    if shares_unresolved and len(levels.targets) >= 2 and not invalid_price_seen \
            and entry_price is not None and entry_price > 0 and (hits or stop_ev):
        scenario_pcts = tuple(x / 100 for x in equal_split_scenario_shares(len(levels.targets)))
        s_pnl, s_r, s_realized, _fs = _money_for(scenario_pcts) if entry_money_ok else (None, None, None, None)
        out["equal_split_scenario"] = {
            "basis": "ASSUMED_EQUAL_SCENARIO", "official": False, "denominator": 0,
            "shares_pct": [_str(x * 100) for x in scenario_pcts],
            "pnl_pct": _str(s_pnl), "r_multiple": _str(s_r),
            "realized_pct": _str(s_realized * 100) if s_realized is not None else None,
            "label_ar": "سيناريو افتراضي بتوزيع متساوٍ — ليس نتيجة رسمية ولا يدخل المقام"}
    # First-level R estimate: labeled, outside official result/denominator.
    if _entry_levels and not entry_money_ok and risk and not stop_wrong_side \
            and entry_price is not None and entry_price > 0 and not invalid_price_seen:
        est_r = None
        if close_pcts is not None and (hits or stop_ev):
            _w, _legs = _legs_for(close_pcts)
            est_r = sum(w * sign * (p - entry_price) / risk for w, p in _legs)
        elif levels.targets:
            est_r = sign * (levels.targets[0] - entry_price) / risk
        out["estimated_first_level_r"] = {
            "value": _str(est_r), "basis": "ESTIMATED_FIRST_LEVEL", "official": False,
            "denominator": 0, "label_ar": "R تقديري من المستوى الأول — ليس R المركز ولا يدخل المقام"}
    out["shares_axis"] = shares_axis
    out["entry_weights_axis"] = entry_axis
    # Per-target / stop contributions from the actual events and written
    # shares — the evidence a claim comparison may cite. Never inferred
    # from a rounded total: a contribution exists only where a hit event
    # and a usable share both exist.
    _contrib = []
    if close_pcts is not None and entry_price is not None and entry_price > 0 and not invalid_price_seen:
        for _n, (_when, _exit_px) in sorted(hits.items()):
            if _exit_px is None:
                continue
            _w = close_pcts[_n - 1]
            _contrib.append({
                "target": f"TP{_n}", "target_index": _n,
                "share_pct": _str(_w * 100),
                "exit_price": _price(_exit_px),
                "contribution_pct": _str(_w * sign * (_exit_px - entry_price) / entry_price * 100),
                "contribution_r": _str(_w * sign * (_exit_px - entry_price) / risk) if risk and not stop_wrong_side else None,
                "time": _when.isoformat() if _when else None,
            })
        if stop_ev and stop_ev[1] is not None:
            _hit_w = sum((close_pcts[_n - 1] for _n in hits), Decimal(0))
            if _hit_w < 1:
                _w = Decimal(1) - _hit_w
                _contrib.append({
                    "target": "SL", "target_index": None,
                    "share_pct": _str(_w * 100),
                    "exit_price": _price(stop_ev[1]),
                    "contribution_pct": _str(_w * sign * (stop_ev[1] - entry_price) / entry_price * 100),
                    "contribution_r": _str(_w * sign * (stop_ev[1] - entry_price) / risk) if risk and not stop_wrong_side else None,
                    "time": stop_ev[0].isoformat() if stop_ev[0] else None,
                })
    out["contributions"] = _contrib
    out["claim_basis"] = {
        "denominator": (out.get("result_contract") or {}).get("denominator") if isinstance(out.get("result_contract"), dict) else None,
        "shares_status": shares_axis.get("status"),
        "market": levels.market,
        "window_start": window_start.isoformat() if window_start else None,
        "unit": "price_pct",
        "costs_included": False,
        "leverage_applied": False,
    }
    first_tp_min = min((_minutes(entry_time, h[0]) for h in hits.values() if h[0]), default=None)
    ep_ok = entry_price is not None and entry_price.is_finite() and entry_price > 0  # PR A: malformed entry blocks derived math
    planned_rr = (sign * (levels.targets[-1] - entry_price) / risk) if (levels.targets and risk and ep_ok and not stop_wrong_side) else None
    out.update(status=status, entry_price=_price(entry_price), pnl_pct=_str(pnl_pct), r_multiple=_str(r_mult),
               planned_rr=_str(planned_rr), time_to_first_target_min=first_tp_min,
               ambiguity_count=sum(1 for e in evs if e[0] == "AMBIGUOUS"),
               ambiguous=ambiguous, timeline=timeline, close_time=close_time.isoformat() if close_time else None,
               duration_min=_minutes(entry_time, close_time),
               time_to_entry_min=_minutes(window_start, entry_time),
               targets=[{"n": i + 1, "level": _price(level),
                         "planned_pct": _str(sign * (level - entry_price) / entry_price * 100) if ep_ok else None,
                         "planned_r": _str(sign * (level - entry_price) / risk) if risk and ep_ok and not stop_wrong_side else None,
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
    out["axes"] = axes_model(
        lifecycle=status,
        hits=[{"n": t["n"], "hit": t["hit"], "time": t["time"]} for t in out["targets"]],
        money={"pnl_pct": out["pnl_pct"], "r_multiple": out["r_multiple"],
               "note": out.get("pnl_note"), "realized_pct": out.get("realized_pct"),
               "residual_pct": out.get("residual_pct"), "unallocated_pct": out.get("unallocated_pct")},
        shares_axis=shares_axis, entry_axis=entry_axis)
    out["result_contract"] = measurement_contract(out, raw_pnl=pnl_pct, raw_r=r_mult,
                                                  raw_realized=realized_share, raw_unallocated=unallocated_share,
                                                  market=levels.market, market_basis=levels.market_basis)
    if isinstance(out.get("claim_basis"), dict):
        out["claim_basis"]["denominator"] = (out["result_contract"] or {}).get("denominator")
    return out


def claim_from_stated(closed_result: dict | None, stop_loss: Any = None) -> dict | None:
    """What the source itself said about the finished trade, from the stored closed-result label. None = nothing stated.

    Readings made, all unambiguous: stated exit price equals the stop -> STOP; stated result negative (exit not the stop)
    -> LOSS; stated result positive -> PROFIT. Anything else is not a comparable claim."""
    if not closed_result:
        return None
    pct, exit_price, stop = _d(closed_result.get("stated_result_pct")), _d(closed_result.get("exit_price")), _d(stop_loss)
    # A declared basis travels only when the stored label itself carries
    # one; absent that, the magnitude basis is unproven (never assumed
    # price/unleveraged) and claim_comparison says so.
    declared = closed_result.get("basis") if isinstance(closed_result.get("basis"), dict) else None
    extra = {"basis": declared} if declared else {}
    if exit_price is not None and stop is not None and exit_price == stop:
        return {"final": "STOP", "stated_pct": _str(pct), **extra}
    if pct is not None and pct < 0:
        return {"final": "LOSS", "stated_pct": _str(pct), **extra}
    if pct is not None and pct > 0:
        return {"final": "PROFIT", "stated_pct": _str(pct), **extra}
    return {"final": None, "stated_pct": _str(pct), **extra}


CLAIM_MAGNITUDE_TOLERANCE_PP = Decimal("0.50")
CLAIM_MAGNITUDE_TOLERANCE_REL = Decimal("0.05")


def claim_comparison(claim: dict | None, measurement: dict | None,
                     caveats: Sequence[str] = (), basis: dict | None = None) -> dict:
    """Two separate verdicts on a source claim: the EVENT (did what was
    claimed happen) and the MAGNITUDE (does the stated number match the
    measured number on a declared basis). A sign match alone never proves
    the magnitude; a basis mismatch (denominator, shares, market, window,
    unit, costs, leverage) blocks the magnitude verdict without inventing
    a contradiction. Contributions come from measured events/shares."""
    out = {
        "event_verdict": "UNVERIFIABLE", "event_reason": "NO_STATED_RESULT",
        "magnitude_verdict": "UNVERIFIABLE", "magnitude_reason": "NO_STATED_PCT",
        "stated_pct": (claim or {}).get("stated_pct"),
        "measured_pct": (measurement or {}).get("pnl_pct"),
        "tolerance_pp": str(CLAIM_MAGNITUDE_TOLERANCE_PP),
        "basis": basis if basis is not None else (measurement or {}).get("claim_basis"),
        "contributions": (measurement or {}).get("contributions") or [],
    }
    if claim and claim.get("final") is None and claim.get("stated_pct") is not None:
        out["event_reason"] = out["magnitude_reason"] = "STATED_NOT_COMPARABLE"
        return out
    if not claim or claim.get("final") not in {"STOP", "TARGETS", "OPEN", "PROFIT", "LOSS"}:
        return out
    if not measurement:
        out["event_reason"] = out["magnitude_reason"] = "NO_MEASUREMENT"
        return out
    if "PARTIAL_COVERAGE" in caveats:
        out["event_reason"] = out["magnitude_reason"] = "PARTIAL_COVERAGE"
        return out
    if caveats:
        out["event_reason"] = out["magnitude_reason"] = "ENTRY_UNCERTAIN"
        return out
    if measurement.get("ambiguous"):
        out["event_reason"] = out["magnitude_reason"] = "AMBIGUOUS_ORDER"
        return out
    status = measurement.get("status")
    pnl = _d(measurement.get("pnl_pct"))
    # A stated magnitude is a magnitude claim, not a direction signal:
    # without a measured magnitude there is no agreement to declare, even
    # when the closing event matches (phase-10: LSK +0.95% / BTC +0.04% /
    # XPL 0.00% all showed "متوافق (النتيجة نفسها)" with pnl unmeasured).
    _stated_early = _d(claim.get("stated_pct"))
    # --- event verdict ---
    if status == "NOT_ENTERED":
        out["event_verdict"], out["event_reason"] = "DIFFER", "ENTRY_NOT_REACHED"
    elif claim["final"] == "PROFIT":
        if pnl is None:
            out["event_reason"] = "NO_MEASUREMENT"
        elif pnl > 0:
            out["event_verdict"] = "AGREE"
            out["event_reason"] = "SAME_DIRECTION_PART" if status == "OPEN" else "SAME_DIRECTION"
        else:
            out["event_verdict"] = "DIFFER"
            out["event_reason"] = "CLAIM_PROFIT_MEASURED_ZERO" if pnl == 0 else "CLAIM_PROFIT_MEASURED_LOSS"
    elif claim["final"] == "LOSS":
        if status == "CLOSED_STOP" or (pnl is not None and pnl < 0):
            out["event_verdict"], out["event_reason"] = "AGREE", "SAME_DIRECTION_LOSS"
        elif status == "CLOSED_TARGETS":
            out["event_verdict"], out["event_reason"] = "DIFFER", "CLAIM_LOSS_MEASURED_TARGETS"
        else:
            out["event_reason"] = "LOSS_VS_OPEN"
    else:
        measured = {"CLOSED_STOP": "STOP", "CLOSED_TARGETS": "TARGETS", "OPEN": "OPEN"}.get(status)
        if measured != claim["final"]:
            out["event_verdict"] = "DIFFER"
            out["event_reason"] = f"CLAIM_{claim['final']}_MEASURED_{measured}"
        else:
            hit = sum(1 for t in measurement.get("targets") or [] if t.get("hit"))
            if claim.get("targets_hit") is not None and int(claim["targets_hit"]) != hit:
                out["event_verdict"], out["event_reason"] = "DIFFER", "TARGET_COUNT"
            else:
                out["event_verdict"], out["event_reason"] = "AGREE", "SAME_OUTCOME"
    # A stated magnitude with no measured magnitude never agrees, even when
    # the closing event matches; an event difference already named stands.
    if _stated_early is not None and pnl is None and status != "NOT_ENTERED" \
            and out["event_verdict"] == "AGREE":
        out["event_verdict"] = "UNVERIFIABLE"
        out["event_reason"] = "NO_MEASUREMENT"
    if _stated_early is not None and pnl is not None and out["event_verdict"] == "AGREE" and (
            (_stated_early > 0 and pnl <= 0) or (_stated_early < 0 and pnl >= 0)
            or (_stated_early == 0 and pnl != 0)):
        out["event_verdict"] = "DIFFER"
        out["event_reason"] = "CLAIM_MAGNITUDE_SIGN_DIFFER"
        out["magnitude_verdict"] = "DIFFER"
        out["magnitude_reason"] = "MAGNITUDE_DIFFER"
        return out
    # --- magnitude verdict ---
    stated = _d(claim.get("stated_pct"))
    if stated is None:
        out["magnitude_reason"] = "NO_STATED_PCT"
        return out
    if pnl is None:
        out["magnitude_reason"] = "NO_MEASUREMENT"
        return out
    basis = out["basis"] if isinstance(out["basis"], dict) else {}
    if basis.get("basis_mismatch"):
        out["magnitude_reason"] = "BASIS_MISMATCH:" + str(basis["basis_mismatch"])
        return out
    # Magnitude is judged only on a PROVEN compatible basis: the source
    # number must be proven a price return with no leverage applied, the
    # same basis as the measurement (unit price_pct, leverage_applied
    # False). A stated % of unknown basis may be a leveraged/margin
    # return; comparing it to the price return would invent a verdict.
    # The event verdict above stands independently either way.
    claim_basis = claim.get("basis") if isinstance(claim.get("basis"), dict) else {}
    claim_unit = claim_basis.get("unit", basis.get("claim_unit"))
    claim_lev_applied = claim_basis.get("leverage_applied", basis.get("claim_leverage_applied"))
    claim_lev = _d(claim_basis.get("leverage", basis.get("claim_leverage")))
    if claim_unit != "price_pct" or not (claim_lev_applied is False or claim_lev == 1):
        out["magnitude_reason"] = "BASIS_UNPROVEN_LEVERAGE_OR_PRICE"
        return out
    if status == "OPEN":
        out["magnitude_reason"] = "MEASURED_PART_ONLY"
        return out
    tolerance = max(CLAIM_MAGNITUDE_TOLERANCE_PP, abs(stated) * CLAIM_MAGNITUDE_TOLERANCE_REL)
    out["tolerance_pp"] = _str(tolerance)
    out["difference_pp"] = _str(pnl - stated)
    if abs(pnl - stated) <= tolerance:
        out["magnitude_verdict"], out["magnitude_reason"] = "AGREE", "MAGNITUDE_WITHIN_TOLERANCE"
    else:
        out["magnitude_verdict"], out["magnitude_reason"] = "DIFFER", "MAGNITUDE_DIFFER"
    return out


def claim_verdict(claim: dict | None, measurement: dict | None, caveats: Sequence[str] = ()) -> tuple[str, str]:
    """Legacy (verdict, reason) pair over claim_comparison: a magnitude
    difference is a difference even when the event direction agrees —
    sign alone never proved the claim."""
    cmp_ = claim_comparison(claim, measurement, caveats)
    if cmp_["event_verdict"] == "DIFFER":
        return "DIFFER", cmp_["event_reason"]
    if cmp_["magnitude_verdict"] == "DIFFER":
        return "DIFFER", "MAGNITUDE_DIFFER"
    if cmp_["event_verdict"] == "AGREE":
        return "AGREE", cmp_["event_reason"]
    return "UNVERIFIABLE", cmp_["event_reason"]
