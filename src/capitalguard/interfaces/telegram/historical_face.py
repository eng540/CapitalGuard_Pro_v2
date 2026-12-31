"""Historical face (outputs package F): one qualified-result model.

Pure presentation over the existing measurement engine's numbers — no new
engine, no recomputation.  The first line is the qualified result itself
(partial constrained with its remainder, or closed, or honestly not yet),
never «تم استخراج التوصية» and never an internal measurement/money/
distribution section heading.  Times name one zone (Asia/Aden) and an old
post is aged in words; an assumed/unstated market never stands in the main
identity line — it is declared below with its correction path.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from html import escape
from typing import Any, Mapping

ADEN = timezone(timedelta(hours=3))  # Asia/Aden is UTC+3 year-round.


def _dt(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        parsed = value
    elif value:
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def aden_stamp(value: Any) -> str:
    parsed = _dt(value)
    if parsed is None:
        return "وقت النشر غير مثبت"
    return parsed.astimezone(ADEN).strftime("%Y-%m-%d %H:%M") + " بتوقيت عدن"


def age_notice(source_timestamp: Any, *, now: datetime | None = None) -> str:
    """Material age in words («قبل سنة»); empty for a fresh post."""
    parsed = _dt(source_timestamp)
    if parsed is None:
        return ""
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    days = (now - parsed).days
    if days < 30:
        return ""
    if days < 365:
        months = max(1, days // 30)
        return "قبل شهر" if months == 1 else "قبل شهرين" if months == 2 else f"قبل {months} أشهر"
    years = days // 365
    return "قبل سنة" if years == 1 else "قبل سنتين" if years == 2 else f"قبل {years} سنوات"


def source_line(source_title: Any, source_timestamp: Any, *, now: datetime | None = None) -> str:
    """Source + age + one named zone; never a UTC/Aden mix in one message."""
    parts = []
    if source_title:
        parts.append(f"المصدر: {escape(str(source_title))}")
    age = age_notice(source_timestamp, now=now)
    if age:
        parts.append(f"نُشرت {age}")
    parts.append(aden_stamp(source_timestamp))
    return " · ".join(parts)


def _pct(value: Any) -> str | None:
    if value is None:
        return None
    try:
        return f"{float(value):+.2f}%"
    except (TypeError, ValueError):
        return None


def _share(value: Any) -> str | None:
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return f"{number:g}%"


def qualified_title(candidate: Mapping[str, Any] | Any, replay: Mapping[str, Any] | None,
                    *, market_label: str | None = None) -> str:
    """First line: identity + qualified result (partial with remainder first).

    ``market_label`` is passed only when the market is stated/confirmed; an
    assumed or unstated market is omitted here by the caller.
    """
    get = (lambda k: candidate.get(k)) if isinstance(candidate, Mapping) else (
        lambda k: getattr(candidate, k, None))
    asset = get("asset") or get("symbol") or "الأصل غير مؤكد"
    side = str(get("side") or get("direction") or "").upper()
    identity = " ".join(p for p in (str(asset), side if side in {"LONG", "SHORT"} else "",
                                    market_label or "") if p)
    replay = replay or {}
    measurement = replay.get("measurement") if isinstance(replay.get("measurement"), Mapping) else {}
    contract = measurement.get("result_contract") if isinstance(
        measurement.get("result_contract"), Mapping) else {}
    status = str(measurement.get("status") or replay.get("lifecycle_status") or "").upper()
    availability = str(contract.get("availability") or "")
    value = _pct(contract.get("value", measurement.get("pnl_pct")))
    residual = _share(contract.get("residual_pct", measurement.get("residual_pct")))
    realized_share = _share(contract.get("realized_pct", measurement.get("realized_pct")))

    # One eligibility/lifecycle decision for title and detail alike: a
    # reused mismatched plan, an unverifiable close, or partial coverage
    # must qualify the first line itself, never only a later caveat.
    reuse = str(replay.get("record_reuse") or "")
    coverage = str(replay.get("coverage_status") or "").upper()
    replay_status = str(replay.get("replay_status") or "").upper()
    partial_coverage = coverage in {"PARTIAL_WINDOW", "GAPPED", "UNAVAILABLE"} or \
        replay_status in {"PARTIAL", "PARTIAL_WINDOW", "REPLAY_PARTIAL"}
    # A zone edge-order result is the result section's own outcome: the
    # entry-price measurement below it is suppressed on the card, so the
    # title must name the zone outcome, never the measurement's pending
    # state (2026-12-31 BTC zone report: title «بانتظار الدخول» over a
    # filled, target-closed zone result).
    zones = replay.get("zones") if isinstance(replay.get("zones"), Mapping) else {}
    zone_result = None
    if zones.get("mode") == "EDGE_ORDER" and zones.get("status") == "OK":
        zone_state = str(zones.get("state") or "").upper()
        try:
            r_value = float(zones["r_multiple"]) if zones.get("r_multiple") is not None else None
        except (TypeError, ValueError):
            r_value = None
        r_text = f"{r_value:+.2f}R" if r_value is not None else None
        if zone_state == "CLOSED_TARGETS":
            zone_result = ("مغلقة كلياً بتحقيق الأهداف · النتيجة " + r_text) if r_text else \
                "مغلقة بتحقيق الأهداف · النتيجة بوحدة R غير متاحة"
        elif zone_state == "CLOSED_STOP":
            zone_result = ("مغلقة كلياً عند وقف الخسارة · النتيجة " + r_text) if r_text else \
                "مغلقة عند وقف الخسارة · النتيجة بوحدة R غير متاحة"
        elif zone_state == "ACTIVE":
            zone_result = "نشطة · دخل عند حافة المنطقة" + (
                f" · المحقّق {r_text}" if r_text else "")
        elif zone_state == "MISSED":
            zone_result = "فاتت · بلغ السعر هدفاً قبل لمس حافة المنطقة"
        elif zone_state == "ALL_TARGETS_PASSED_AT_PUBLICATION":
            zone_result = "كل الأهداف كانت متجاوزة عند النشر · لا نتيجة"
        elif zone_state == "NOT_ENTERED":
            zone_result = "بانتظار الدخول · لا نتيجة بعد"
    if reuse == "PRE_EXISTING_MATERIALIZATION_PLAN_MISMATCH":
        result = "لا نتيجة للقراءة الحالية · القياس أدناه لخطة سابقة مختلفة"
    elif zone_result is not None:
        result = zone_result
    elif status in {"NOT_ENTERED", "STOP_BEFORE_ENTRY"} or availability == "NOT_ENTERED":
        result = "لم يصل السعر إلى الدخول · لا نتيجة"
    elif status == "CLOSED_UNVERIFIABLE" or replay_status == "COMPLETED_UNVERIFIABLE":
        result = "مغلقة · تعذر التحقق الكامل من ترتيب الأحداث"
        if realized_share not in (None, "0%"):
            result += f" · أُغلق {realized_share}"
        result += f" · المحقّق {value}" if value else " · لا نتيجة نهائية"
        if residual not in (None, "0%"):
            result += f" · المتبقي {residual} غير محسوم"
    elif availability == "PARTIAL_REALIZED_ONLY" or (
            status.startswith("CLOSED") and residual not in (None, "0%")):
        # Financial completeness from the contract before lifecycle: all
        # targets hit at partial shares is still partial, never full close.
        result = ("نشطة جزئياً · " if status == "OPEN" else "جزئية · ") + (f"أُغلق {realized_share} · " if realized_share not in (None, "0%") else "") + \
            (f"المحقّق {value}" if value else "لا نتيجة محققة بعد") + \
            (f" · المتبقي {residual} مفتوح" if residual not in (None, "0%") else "")
    elif status.startswith("CLOSED"):
        reason = {"CLOSED_TARGETS": "بتحقيق الأهداف", "CLOSED_STOP": "عند وقف الخسارة"}.get(status, "")
        result = f"مغلقة كلياً {reason} · النتيجة {value}".replace("  ", " ") if value else \
            f"مغلقة كلياً {reason} · لا نتيجة قابلة للقياس".replace("  ", " ")
    elif status == "OPEN" or availability == "PARTIAL_REALIZED_ONLY":
        if value is not None and residual not in (None, "0%"):
            closed = f"أُغلق {realized_share} · " if realized_share not in (None, "0%") else ""
            result = f"نشطة جزئياً · {closed}المحقّق {value} · المتبقي {residual} مفتوح"
        elif value is not None:
            result = f"نشطة · المحقّق {value}" + (f" · المتبقي {residual} مفتوح" if residual else "")
        else:
            result = "نشطة · لا نتيجة محققة بعد" + (f" · المتبقي {residual} مفتوح" if residual else "")
    elif value is not None and availability == "MEASURED":
        result = f"النتيجة {value}"
    elif value is not None:
        result = f"النتيجة {value}" + (f" · المتبقي {residual} مفتوح" if residual not in (None, "0%") else "")
    elif str(replay.get("replay_status") or "").upper() in {"PENDING_ORDER"} or status == "PENDING_ORDER":
        result = "بانتظار الدخول · لا نتيجة بعد"
    else:
        result = "لا نتيجة نهائية بعد"
    if reuse and reuse != "PRE_EXISTING_MATERIALIZATION_PLAN_MISMATCH":
        result = f"نتيجة سجل سابق · {result}"
    if partial_coverage and reuse != "PRE_EXISTING_MATERIALIZATION_PLAN_MISMATCH":
        result += " · تغطية جزئية، ليست نتيجة نهائية"
    return f"<b>{escape(identity)} — {escape(result)}</b>"


def market_correction_line(assumed_market: Any, stated_market: Any = None) -> str:
    """Actual measured series vs stated market, below the main identity.

    A stated market is never denied: when the measured series differs
    (fallback/reuse), both are named; only a truly unstated market is
    called unstated."""
    labels = {"SPOT": "فوري Spot", "FUTURES": "العقود الآجلة Futures"}
    label = labels.get(str(assumed_market or "").upper())
    stated = labels.get(str(stated_market or "").upper())
    if label and stated and stated == label:
        return (f"السوق المعلن في المصدر: {stated} · سوق المحاكاة: {label} "
                "(سلسلة محفوظة/بديلة بنفس السوق المعلن).")
    if label and stated and stated != label:
        return (f"سوق المحاكاة: {label} · السوق المعلن في المصدر: {stated}؛ "
                "قيس على سلسلة المحاكاة هذه لا على السوق المعلن، فالنتيجة مؤهلة بهذا الفرق. "
                "صحّح السوق من «بطاقة يدوية موثقة» فيُعاد القياس على السوق الصحيح.")
    if label:
        return (f"سوق المحاكاة: {label} · السوق غير مذكور في المصدر؛ قيس على {label.split()[-1]} افتراضاً معلناً لا حقيقة مذكورة. "
                "إن كان السوق غير ذلك صحّحه من «بطاقة يدوية موثقة» فيُعاد القياس على السوق الصحيح.")
    if stated:
        return f"السوق المعلن في المصدر: {stated}."
    return ("السوق غير مذكور في المصدر، فلا يُفترض سوق في النتيجة. "
            "صحّحه من «بطاقة يدوية موثقة» ليُقاس على السوق الصحيح.")


# Raw internal terms that must never stand unexplained on the historical
# face.  The channel card's 2k face is a different, governing surface and
# is not rewritten here.
_TERM_REPLACEMENTS = (
    ("R:R المخطط", "العائد مقابل المخاطرة المخطط"),
    ("R:R", "العائد مقابل المخاطرة"),
    ("لم تُعتبر Replay موثقًا", "لم تُعتبر محاكاة موثقة"),
    ("تحتاج Evidence وReplay مستقلين", "تحتاج دليلاً ومحاكاة مستقلين"),
    ("بيانات السوق وReplay", "بيانات السوق والمحاكاة"),
    ("Replay", "المحاكاة"),
    ("Evidence", "الدليل"),
)


def defined_terms(text: str) -> str:
    for raw, defined in _TERM_REPLACEMENTS:
        text = text.replace(raw, defined)
    return text
