"""PR B (owner 153857997, stage B): one lifecycle result card in Core.

A single Core model for the result card, consumed by the Telegram bot and channel renderers and
shared numerically with Web through the A1 contract. Core alone decides what the result is; the
interfaces only render this model (owner control 1). The model carries the A1 result contract
verbatim (value/unit/denominator/basis/availability/sign/close reason/realized/residual) and adds
presentation-neutral structure: numbered targets with their stated shares and hit marks, the
residual, provenance, and a short warning beside any limited result. Privacy: there is no channel
variant and no line dropping anywhere; `privacy` is a marking only (owner 155067237). The surfaces
decide which cards they show: the simulation card is rendered in private flows only, and the stored
closed card carries no private-only fields, so one renderer serves bot and channel identically.
"""
from __future__ import annotations

from typing import Any, Mapping, Optional, Sequence

_AVAILABILITY_AR = {
    "MEASURED": "نتيجة محسوبة من الأحداث",
    "PARTIAL_REALIZED_ONLY": "الجزء المحقق فقط، والمتبقي معلن",
    "NOT_ENTERED": "لم تدخل الصفقة",
    "SHARES_UNKNOWN": "لا نتيجة: توزيع الإغلاق غير مذكور في المصدر",
    "SHARES_INVALID": "لا نتيجة: نسب الإغلاق المذكورة متعارضة",
    "RISK_UNCALCULABLE": "لا نتيجة: المخاطرة غير قابلة للحساب (الدخول يساوي الوقف)",
    "INVALID_VALUE": "لا نتيجة: سعر غير صالح في حدث مقبول بالمحاكاة",
    "NO_RESULT": "لا نتيجة قابلة للقياس",
}

_BASIS_AR = {
    "MEASURED": "قياس من أحداث السوق المخزنة",
    "WEIGHTED_EXITS": "مخارج موزونة الحجم",
    "LEGACY_LAST_EXIT": "سجل قديم بآخر خروج",
    "EXITS_INCOMPLETE": "مخارج غير مكتملة",
    "DECLARED": "معلن في المصدر",
}

_CLOSE_REASON_AR = {
    "TARGETS": "أُغلقت بتحقيق كل الأهداف",
    "STOP": "أُغلق المتبقي بالوقف",
    "EXPIRED": "انتهت صلاحيتها",
    "MANUAL": "أُغلقت يدوياً",
    "OPEN": "ما زالت مفتوحة",
    "NOT_ENTERED": "لم تدخل",
    "UNKNOWN": "سبب غير موثق",
}

_SIGN_AR = {"WIN": "ربح", "LOSS": "خسارة", "BREAKEVEN": "تعادل", "NONE": ""}

_MARKET_BASIS_AR = {"WRITTEN": "مذكور", "INFERRED": "مستنتج", "ASSUMED": "افتراضي", "USER_CONFIRMED": "مصحح بتأكيد المستخدم"}

# A marking only: no renderer drops lines by it and there is no channel variant. It records that
# the measurement (simulation) card is intended for private surfaces; actual surface selection
# happens at the call sites, not here (owner 155067237: corrected to the implemented truth).
PRIVATE = "private"


def measurement_card_model(measurement: Mapping[str, Any], *, shares: Optional[Sequence[Any]] = None,
                           verdict: Optional[tuple] = None, stated_pct: Optional[str] = None,
                           caveats: Sequence[str] = (), series_label: Optional[str] = None,
                           data_line: Optional[str] = None, leverage: Any = None, header: Any = None,
                           claim_comparison: Optional[dict] = None,
                           stop_condition: Any = None, market_price: Optional[Mapping[str, Any]] = None) -> dict:
    """The one result-card model for a replayed/simulated trade, built on the A1 contract."""
    contract = measurement.get("result_contract") or {}
    availability = str(contract.get("availability") or "")
    if not availability:
        # Legacy callers without a contract: derive the minimum honest availability, never a guess.
        status = str(measurement.get("status") or "")
        if status == "NOT_ENTERED":
            availability = "NOT_ENTERED"
        elif measurement.get("pnl_pct") is not None:
            availability = "PARTIAL_REALIZED_ONLY" if measurement.get("pnl_note") == "REALIZED_PART_ONLY" else "MEASURED"
        else:
            availability = "NO_RESULT"
    value = contract.get("value", measurement.get("pnl_pct"))
    r_block = contract.get("r_multiple") or {}
    targets = []
    for t in measurement.get("targets") or []:
        n = t.get("n")
        share = None
        if shares and isinstance(n, int) and 1 <= n <= len(shares):
            share = shares[n - 1]
        if share in (0, "0", "0.0", "0.00", 0.0):
            share = None  # a zero is absence, never a displayed share (stage 6)
        targets.append({
            "n": n, "level": t.get("level"), "share_pct": share,
            "planned_pct": t.get("planned_pct"), "planned_r": t.get("planned_r"),
            "hit": bool(t.get("hit")), "time": t.get("time"),
            "minutes_from_entry": t.get("minutes_from_entry"),
            "planned": bool(t.get("planned", False)),
        })
    warnings: list[str] = []
    if availability == "PARTIAL_REALIZED_ONLY":
        warnings.append("⚠️ النتيجة للجزء المحقق فقط؛ المتبقي مفتوح وغير محسوم.")
    if contract.get("complete") is False and availability == "MEASURED" and contract.get("unallocated_pct") not in (None, "0.00", "0.0"):
        warnings.append("⚠️ النتيجة تغطي الحصص المعلنة فقط؛ جزء من المركز بلا تخصيص موثق.")
    if any(str(n).startswith("PLANNED_PRICE_FALLBACK") for n in contract.get("notes") or []):
        warnings.append("⚠️ بعض أسعار الأحداث غير مسجلة؛ استُخدم سعر الخطة وموسوم بأنه مخطط.")

    # Stage 6: one Core model, four separated axes, general first. The
    # equal-split scenario and the estimated first-level R travel as their
    # own labelled blocks, outside the official result and denominator;
    # the distribution axis states its basis (stated / partial / unknown)
    # with remainder and unallocated declared, never normalized.
    scenario = measurement.get("equal_split_scenario") or contract.get("equal_split_scenario")
    estimated_r = measurement.get("estimated_first_level_r") or contract.get("estimated_first_level_r")
    shares_axis = measurement.get("shares_axis") or {}
    distribution_basis = (
        shares_axis.get("basis") or contract.get("shares_basis")
        or ("STATED" if contract.get("complete") is True
            else "PARTIAL" if contract.get("unallocated_pct") not in (None, "0.00", "0.0")
            else "UNKNOWN" if availability == "SHARES_UNKNOWN" else None))
    hits = [t for t in targets if t["hit"]]
    axes = {
        "status": {"lifecycle": str(measurement.get("status") or ""),
                   "availability": availability,
                   "availability_ar": _AVAILABILITY_AR.get(availability, "لا نتيجة قابلة للقياس"),
                   "close_reason_ar": _CLOSE_REASON_AR.get(str(contract.get("close_reason") or ""), None)},
        "hits": {"targets_hit": len(hits), "targets_total": len(targets),
                 "targets": targets},
        "money": {"value": value, "r_value": r_block.get("value", measurement.get("r_multiple")),
                  "r_partial": bool(r_block.get("partial", measurement.get("pnl_note") == "REALIZED_PART_ONLY")),
                  "denominator": contract.get("denominator"),
                  "costs_label_ar": (contract.get("costs") or {}).get("label_ar")
                  or "قبل الرسوم والتمويل والانزلاق — لم تُحتسب"},
        "distribution": {"basis": distribution_basis,
                         "basis_ar": {"STATED": "حصص مذكورة في المصدر",
                                      "PARTIAL": "حصص مذكورة جزئياً كما كُتبت، بلا إكمال",
                                      "UNKNOWN": "توزيع الإغلاق غير مذكور في المصدر"}.get(
                                          str(distribution_basis or ""), None),
                         "residual_pct": contract.get("residual_pct", measurement.get("residual_pct")),
                         "unallocated_pct": contract.get("unallocated_pct", measurement.get("unallocated_pct")),
                         "equal_split_scenario": scenario},
    }
    summary_ar = _AVAILABILITY_AR.get(availability, "لا نتيجة قابلة للقياس")
    if availability in {"MEASURED", "PARTIAL_REALIZED_ONLY"} and value is not None:
        summary_ar = f"{_SIGN_AR.get(str(contract.get('sign') or 'NONE'), '')} {value}%".strip()
    stop_condition_value = stop_condition or measurement.get("stop_close") or contract.get("stop_close")
    _stop_condition_ar = None
    if stop_condition_value:
        from capitalguard.application.services.stop_close_evidence import normalize_stop_close
        frame = normalize_stop_close(stop_condition_value)
        _stop_condition_ar = {
            "1h": "وقف الخسارة Stop Loss بشرط إغلاق شمعة ساعة",
            "4h": "وقف الخسارة Stop Loss بشرط إغلاق شمعة 4 ساعات",
            "1d": "وقف الخسارة Stop Loss بشرط إغلاق شمعة يوم",
        }.get(frame or "", "وقف الخسارة Stop Loss بشرط إغلاق موثق في المصدر")

    return {
        "kind": "measurement",
        "axes": axes,
        "summary_ar": summary_ar,
        "equal_split_scenario": scenario,
        "estimated_r": estimated_r,
        "distribution_basis": distribution_basis,
        "stop_condition": stop_condition_value,
        "stop_condition_ar": _stop_condition_ar,
        "market_price": dict(market_price) if market_price else None,
        "lifecycle": str(measurement.get("status") or ""),
        "availability": availability,
        "availability_ar": _AVAILABILITY_AR.get(availability, "لا نتيجة قابلة للقياس"),
        "value": value,
        "unit": str(contract.get("unit") or "PRICE_RETURN_PCT"),
        "sign": str(contract.get("sign") or "NONE"),
        "sign_ar": _SIGN_AR.get(str(contract.get("sign") or "NONE"), ""),
        "basis": str(contract.get("basis") or "MEASURED"),
        "denominator": contract.get("denominator"),
        "basis_ar": _BASIS_AR.get(str(contract.get("basis") or "MEASURED"), "قياس من أحداث السوق المخزنة"),
        "close_reason": contract.get("close_reason"),
        "close_reason_ar": _CLOSE_REASON_AR.get(str(contract.get("close_reason") or ""), None),
        "r_value": r_block.get("value", measurement.get("r_multiple")),
        "r_partial": bool(r_block.get("partial", measurement.get("pnl_note") == "REALIZED_PART_ONLY")),
        "planned_rr": measurement.get("planned_rr"),
        "realized_pct": contract.get("realized_pct", measurement.get("realized_pct")),
        "residual_pct": contract.get("residual_pct", measurement.get("residual_pct")),
        "unallocated_pct": contract.get("unallocated_pct", measurement.get("unallocated_pct")),
        "complete": contract.get("complete"),
        # CG-A05: the costs declaration travels with the number on every card; a legacy
        # measurement without a contract still declares it (nothing here computes costs).
        "costs_included": bool(contract.get("costs_included")),
        "costs_label_ar": (contract.get("costs") or {}).get("label_ar") or "قبل الرسوم والتمويل والانزلاق — لم تُحتسب",
        "entry_planned": measurement.get("entry_planned"),
        "entry_levels": measurement.get("entry_levels"),
        "funded_pct": measurement.get("funded_pct"),
        "entry_price": measurement.get("entry_price"),
        "stop": measurement.get("stop"),
        "targets": targets,
        "targets_renumbered": bool(measurement.get("targets_renumbered")),
        "timeline": list(measurement.get("timeline") or []),
        "duration_min": measurement.get("duration_min"),
        "time_to_entry_min": measurement.get("time_to_entry_min"),
        "time_to_first_target_min": measurement.get("time_to_first_target_min"),
        "mfe_pct": measurement.get("mfe_pct"), "mfe_r": measurement.get("mfe_r"), "mfe_time": measurement.get("mfe_time"),
        "mae_pct": measurement.get("mae_pct"), "mae_r": measurement.get("mae_r"), "mae_time": measurement.get("mae_time"),
        "candles_used": measurement.get("candles_used") or 0,
        "ambiguity_count": measurement.get("ambiguity_count") or 0,
        "ambiguous": bool(measurement.get("ambiguous")),
        "pnl_undecided": bool(measurement.get("pnl_undecided")),
        "market": contract.get("market"),
        "market_basis": contract.get("market_basis"),
        "market_basis_ar": _MARKET_BASIS_AR.get(str(contract.get("market_basis") or ""), None),
        "declared_pct": (contract.get("declared") or {}).get("stated_pct", stated_pct),
        "verdict": verdict,
        "claim_comparison": claim_comparison,
        "warnings": warnings,
        "caveats": tuple(caveats),
        "header": header,
        "notes": list(contract.get("notes") or []),
        "series_label": series_label,
        "data_line": data_line,
        "leverage": leverage,
        "privacy": PRIVATE,  # a measurement replay card carries internal provenance by default
    }


def recommendation_target_exit_evidence(rec: Any) -> dict:
    """Only target-linked accounting claims, never a plan, touch or matching-price guess."""
    import re
    from capitalguard.application.services.position_returns import _d

    rows, ambiguous = {}, set()
    for event in getattr(rec, "events", None) or ():
        target = re.fullmatch(r"TP([1-9][0-9]{0,2})_HIT", str(getattr(event, "event_type", "")))
        if not target:
            continue
        n = int(target[1])
        data = getattr(event, "event_data", None)
        data = data if isinstance(data, Mapping) else {}
        scalar = data.get("scalar_target_commit")
        if isinstance(scalar, Mapping):
            px, pct = _d(scalar.get("price")), _d(scalar.get("partial_close_percent"))
        elif (getattr(rec, "native_order_kind", None) in {"BREAKOUT", "LIMIT"}
              and data.get("mode") == f"NATIVE_{rec.native_order_kind}"
              and data.get("revision") == getattr(rec, "native_acceptance_revision", None)
              and data.get("revision")):
            px, pct = _d(data.get("price")), _d(data.get("original_close_percent"))
        else:
            continue
        if px is None or px <= 0 or pct is None or not 0 < pct <= 100:
            continue
        if n in rows:
            ambiguous.add(n)
        else:
            rows[n] = (px, pct)
    return {n: value for n, value in rows.items() if n not in ambiguous}


def recommendation_recorded_result(rec: Any) -> dict:
    """The Core-recorded result for one stored closed record (Recommendation or UserTrade), the only
    value the closed card may show (owner 155073210 fix 1):
    - a native cohort: the canonical typed result from its own FINAL_CLOSE payload; incomplete
      native evidence is NO_RESULT - last-exit arithmetic never substitutes for it;
    - any record with recorded partial exits: the Core-weighted result of those exits
      (position_result over exits_from_events); incomplete exit accounting is NO_RESULT with the
      EXITS_INCOMPLETE basis declared - never a last-exit derivation that bypasses weighted exits;
    - a plain legacy row (no partial events): its stored value/basis (UserTrade columns), or None so
      the model derives it in Core from entry/exit with the declared LEGACY_LAST_EXIT basis.
    """
    from capitalguard.domain.administrative_closure import EXCLUSION, is_administratively_closed
    if is_administratively_closed(rec):
        return {"value": None, "basis": None, "derive_allowed": False, "reason": EXCLUSION}

    from decimal import Decimal
    from capitalguard.application.services.position_returns import (
        _d, _is_partial, exits_from_events, position_result, recorded_recommendation_result)

    native, weighted = recorded_recommendation_result(rec)
    if native:
        return {"value": weighted, "basis": "WEIGHTED_EXITS" if weighted is not None else None,
                "derive_allowed": False}
    events = list(getattr(rec, "events", None) or ())
    # Actual producer payloads: Recommendation partial accounting lives in PARTIAL events
    # (lifecycle_close_percent); UserTrade mirrors use SOURCE_PARTIAL/MANUAL_PARTIAL_CLOSE.
    # A TP*_HIT row carries no accounting by itself and never fabricates an exit row.
    # Record family: a personal UserTrade (close_price / final_pnl_percentage shape, or the read
    # model's marker) accounts in TP*_HIT amounts; a Recommendation accounts in PARTIAL events and
    # its TP*_HIT is a milestone.
    personal_family = (getattr(rec, "record_family", None) == "USER_TRADE"
                       or hasattr(rec, "close_price") or hasattr(rec, "final_pnl_percentage"))
    exit_rows = []
    malformed = False
    for e in sorted(events, key=lambda e: (getattr(e, "event_timestamp", None) is None,
                                           str(getattr(e, "event_timestamp", None) or ""),
                                           getattr(e, "id", 0) or 0)):
        etype = str(getattr(e, "event_type", "") or "")
        if etype != "PARTIAL" and not _is_partial(etype):
            continue
        data = getattr(e, "event_data", None) or {}
        pct = _d(data.get("lifecycle_close_percent", data.get("amount")))
        if data.get("mode") in ("NATIVE_BREAKOUT", "NATIVE_LIMIT"):
            pct = _d(data.get("original_close_percent")) or pct
        if pct is None and etype.startswith("TP") and etype.endswith("_HIT") and not personal_family:
            # Record-family truth: on a Recommendation a TP*_HIT is a milestone only (its close
            # accounting lives in the sibling PARTIAL event); on a personal UserTrade the TP*_HIT
            # itself carries `amount` and IS the accounting; SOURCE_PARTIAL is the tracked mirror.
            continue
        if pct is None or pct <= 0 or _d(data.get("price")) is None:
            # Malformed PRESENT evidence (unparsable share or price) is never treated as absent:
            # it must not silently fall through to a stored/derived substitute value.
            malformed = True
            continue
        exit_rows.append({"price": data.get("price"), "pct": pct})
    if malformed:
        return {"value": None, "basis": "EXITS_INCOMPLETE", "derive_allowed": False}
    if exit_rows:
        exit_px = getattr(rec, "exit_price", None)
        if exit_px in (None, "", 0):
            exit_px = getattr(rec, "close_price", None)  # UserTrade stores the close price
        exit_px = getattr(exit_px, "value", exit_px)  # unwrap domain value objects
        side = getattr(rec, "side", "LONG")
        side = getattr(side, "value", side)
        closed = sum(r["pct"] for r in exit_rows)
        # One boundary rule (owner 155385741 item 3): a positive remainder is a REAL remaining
        # share closed at the exit price - it always gets its row and completes the accounting
        # (99.95 -> the 0.05 row completes to exactly 100). Zero remainder takes no row (a zero
        # share is never written). Any over-100 total keeps flowing into position_result, which
        # declares INCOMPLETE - it is never normalized or accepted.
        remaining = Decimal(100) - closed
        exits = exit_rows + [{"price": exit_px, "pct": remaining}] if remaining > 0 else list(exit_rows)
        entry = getattr(rec, "entry", None)
        entry = getattr(entry, "value", entry)  # unwrap domain value objects (Price)
        res = position_result(entry, side, exits)
        if res["basis"] == "WEIGHTED_EXITS" and abs(res["closed_pct"] - Decimal(100)) <= Decimal("0.05"):
            return {"value": res["weighted_price_return_pct"], "basis": "WEIGHTED_EXITS",
                    "derive_allowed": False}
        return {"value": None, "basis": "EXITS_INCOMPLETE", "derive_allowed": False}
    stored = getattr(rec, "pnl_percentage", None)
    if stored is None:
        # The repository's UserTrade read model maps the stored result as final_pnl_percentage
        # (repository.py:435) - the card must not lose it and fall to last-exit arithmetic.
        stored = getattr(rec, "final_pnl_percentage", None)
    return {"value": stored,
            "basis": getattr(rec, "pnl_basis", None),
            "derive_allowed": True}


def stored_result_card_model(*, pnl_percentage: Any, pnl_basis: Optional[str], exit_price: Any,
                             close_reason: Optional[str], market: Optional[str],
                             activated: bool = True, entry: Any = None, side: Any = None) -> dict:
    """The same card model for a stored closed trade (live/UserTrade record): the A1 stored basis,
    never a 'net' label, and breakeven is a real value. When no result is stored, the value is
    computed here in Core from the stored entry/exit prices with the legacy last-exit basis
    declared - never by interface arithmetic - and when even that is impossible the card says
    NO_RESULT explicitly."""
    from decimal import Decimal, InvalidOperation

    value = None
    try:
        value = None if pnl_percentage is None else str(Decimal(str(pnl_percentage)).quantize(Decimal("0.01")))
    except (InvalidOperation, ValueError):
        value = None
    derived = False
    if value is None and entry not in (None, "", 0) and exit_price not in (None, "", 0) and side:
        from capitalguard.domain.financial_metrics import price_return_pct
        try:
            side_value = getattr(side, "value", side)
            computed = price_return_pct(Decimal(str(entry)), Decimal(str(exit_price)), side_value, strict=True)
        except (InvalidOperation, ValueError, TypeError):
            computed = None
        if computed is not None:
            value = str(computed.quantize(Decimal("0.01")))
            derived = True
    if not activated:
        availability = "NOT_ENTERED"
    elif value is None:
        availability = "NO_RESULT"
    else:
        availability = "MEASURED"
    basis = str(pnl_basis or "LEGACY_LAST_EXIT")
    return {
        "kind": "stored",
        "lifecycle": "CLOSED" if activated else "CANCELLED",
        "availability": availability,
        "availability_ar": _AVAILABILITY_AR.get(availability, "لا نتيجة قابلة للقياس"),
        "value": value,
        "unit": "PRICE_RETURN_PCT",
        "basis": basis,
        "basis_ar": _BASIS_AR.get(basis, _BASIS_AR["LEGACY_LAST_EXIT"]),
        "close_reason": close_reason,
        "close_reason_ar": _CLOSE_REASON_AR.get(str(close_reason or ""), None),
        "exit_price": None if exit_price in (None, "", 0) else str(exit_price),
        "market": market,
        "derived_from_stored_prices": derived,
        "warnings": [] if availability == "MEASURED" else ["لا نتيجة مسجلة لهذه الصفقة."],
        "notes": ["القيمة محسوبة في Core من سعري الدخول والخروج المسجلين بأساس آخر خروج."] if derived else [],
    }
