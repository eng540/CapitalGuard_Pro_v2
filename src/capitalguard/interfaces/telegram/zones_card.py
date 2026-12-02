"""Card lines for the three-zone entry simulation (owner decision 48990658). Text only; every line says it is a
simulation with equal weights (an assumption), never the channel's own accounting."""
from __future__ import annotations

from html import escape
from typing import Any

_ZONE_AR = {"UPPER": "العليا", "MIDDLE": "المنتصف", "LOWER": "السفلى"}
_STATE_AR = {"NOT_ENTERED": "لم يدخل", "ACTIVE": "نشطة", "CLOSED_STOP": "أُغلقت بالوقف", "CLOSED_TARGETS": "أُغلقت بالأهداف"}


_CANCEL_AR = {
    "GAP_STOP": "السعر عند الوقف أو دونه قبل الدخول",
    "MISSED": "بلغ السعر هدفاً قبل الدخول",
    "STOP": "أُغلقت الصفقة بالوقف قبل ملامستها",
    "END": "انتهت الصفقة قبل ملامستها",
}


_COVERAGE_AR = {"PARTIAL_WINDOW": "جزء من النافذة", "PARTIAL": "جزئية", "NONE": "لا بيانات", "GAPS": "فيها فجوات"}


def _t(v: Any) -> str:
    return escape(str(v), quote=False)


def _r(v: Any) -> str:
    try:
        return f"{float(v):+.2f}R"
    except (TypeError, ValueError):
        return "—"


def zones_lines(z: Any) -> list:
    if not isinstance(z, dict) or not z:
        return []
    status = z.get("status")
    if status in ("UNAVAILABLE", "NO_DATA"):
        why = "لم تُحسب في هذه الدفعة (حد الجلب)" if z.get("reason") == "BUDGET" else "تعذّر حساب المناطق الآن (بيانات الأسعار غير متاحة)"
        if z.get("reason") == "NO_COMPLETE_CANDLE":
            why = "لا توجد شمعة مكتملة منذ وقت النشر بعد"
        if z.get("reason") == "SCALE_MISMATCH":
            why = "قد تكون سلسلة السعر بمقياس مختلف عن نطاق الدخول"
        return ["", "<b>الدخول من ثلاث مناطق</b> (محاكاة، أوزان متساوية (افتراض))", "ℹ️ " + why + "."]
    if status == "UNUSABLE":
        why = {"target_inside_range": "هدف داخل نطاق الدخول", "stop_inside_range": "وقف داخل نطاق الدخول"}.get(z.get("reason"))
        return ["", "<b>الدخول من ثلاث مناطق</b> (محاكاة، أوزان متساوية (افتراض))", "ℹ️ لم تُحسب المناطق: " + (why or "مستويات الصفقة لا تسمح بالحساب")]
    if status != "OK":
        return []
    n = int(z.get("zones_filled") or 0)
    out = ["", "<b>الدخول من ثلاث مناطق</b> (" + _t(z.get("label") or "محاكاة، أوزان متساوية (افتراض)") + ")"]
    out.append("فاتت: بلغ السعر هدفاً قبل أي دخول، أُلغيت المناطق" if z.get("state") == "MISSED" else ("لم يدخل من أي منطقة" if n == 0 else f"دخل من {n} من 3 مناطق"))
    for row in z.get("zones") or []:
        name = _ZONE_AR.get(row.get("zone"), _t(row.get("zone")))
        st = row.get("state")
        if st == "FILLED":
            t = str(row.get("fill_time") or "")[11:16]
            out.append(f"• {name} <code>{_t(row.get('level'))}</code>: ✅ نُفّذت عند <code>{_t(row.get('fill_price'))}</code>" + (f" ({t} UTC)" if t else ""))
        elif st == "CANCELLED":
            why = _CANCEL_AR.get(row.get("cancel_reason"), "انتهت الصفقة قبل ملامستها")
            out.append(f"• {name} <code>{_t(row.get('level'))}</code>: أُلغيت ({why})")
        else:
            out.append(f"• {name} <code>{_t(row.get('level'))}</code>: لم تُلمس")
    if n:
        out.append(f"متوسط الدخول: <code>{_t(z.get('average_entry'))}</code> · الحالة: {_STATE_AR.get(z.get('state'), _t(z.get('state')))}")
        try:
            open_pct = float(z.get("open_fraction") or 0) * 100
        except (TypeError, ValueError):
            open_pct = 0.0
        if z.get("r_multiple") is not None:
            out.append(f"النتيجة: {_r(z.get('r_multiple'))} (وحدة R = مخاطرة المركز كاملاً عند المنتصف)")
        elif z.get("realized_r") is not None and open_pct > 0 and z.get("split_stated") is not False and not z.get("approximate"):
            out.append(f"المحقق: {_r(z.get('realized_r'))} · جزء مفتوح {open_pct:.0f}% (بلا تقييم سوقي)")
        elif z.get("split_stated") is False:
            out.append("النتيجة بوحدة R غير متاحة: نسب الإغلاق على الأهداف غير منصوصة في الرسالة")
        elif z.get("approximate"):
            out.append("النتيجة بوحدة R غير معروضة: البيانات تقريبية (دقة أكبر من 5 دقائق أو تغطية ناقصة)")
    b = z.get("baselines") or {}
    if n and b and any(v.get("r_multiple") is not None for v in b.values()):
        out.append("مقارنة بسعر واحد: " + " · ".join(f"{_ZONE_AR[k]} {_r(b[k].get('r_multiple'))}" for k in ("UPPER", "MIDDLE", "LOWER") if k in b and b[k].get("r_multiple") is not None))
    notes = []
    if z.get("gap_through_stop_no_entry"):
        gp, gt = z.get("gap_open_price"), str(z.get("gap_time") or "")[11:16]
        if z.get("gap_candle_index") in (0, None):
            notes.append("سعر بداية المحاكاة" + (f" <code>{_t(gp or z.get('reference_price'))}</code>" if (gp or z.get("reference_price")) else "") + " عند الوقف أو دونه: لم يدخل (الوقف يغلب)")
        else:
            notes.append("فجوة: فتحت الشمعة عند" + (f" <code>{_t(gp)}</code>" if gp else "") + (f" ({gt} UTC)" if gt else "") + " عند الوقف أو دونه قبل أي دخول (الوقف يغلب)")
    if int(z.get("far_entry_levels") or 0):
        notes.append("مستوى دخول بعيد عن السوق نُفِّذ فوراً في هذا النموذج، بينما إعادة التشغيل الصارمة تنتظر وصول السعر إليه")
    if str(z.get("market_used") or "").upper() == "SPOT":
        notes.append("سلسلة SPOT")
    if z.get("interval") and z.get("interval") not in ("1m",):
        notes.append(f"الدقة {z['interval']}")
    if int(z.get("ambiguous_same_candle") or 0):
        notes.append("ترتيب الهدف والدخول داخل الشمعة نفسها غير محسوم (لم يُحتسب في تلك الشمعة)")
    if z.get("coverage") and str(z.get("coverage")).upper() not in ("FULL", "NONE"):
        notes.append("تغطية بيانات الأسعار للمناطق: " + _COVERAGE_AR.get(str(z.get("coverage")).upper(), _t(z.get("coverage"))) + " (غير كاملة)")
    if notes:
        out.append("ℹ️ " + " · ".join(notes))
    return out
