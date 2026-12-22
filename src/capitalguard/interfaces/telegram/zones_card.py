"""Card lines for the three-zone entry simulation . Text only; every line says it is a
simulation with equal weights (an assumption), never the channel's own accounting."""
from __future__ import annotations

from datetime import datetime, timezone
from html import escape
from typing import Any

_ZONE_AR = {"UPPER": "العليا", "MIDDLE": "المنتصف", "LOWER": "السفلى"}
_STATE_AR = {"NOT_ENTERED": "لم يدخل", "ACTIVE": "نشطة", "CLOSED_STOP": "أُغلقت بالوقف", "CLOSED_TARGETS": "أُغلقت بالأهداف"}


_CANCEL_AR = {
    "GAP_STOP": "السعر عند الوقف أو دونه قبل الدخول",
    "CLOSE_STOP": "تحقق شرط إغلاق الوقف قبل الدخول",
    "MISSED": "بلغ السعر هدفاً قبل الدخول",
    "STOP": "أُغلقت الصفقة بالوقف قبل ملامستها",
    "END": "انتهت الصفقة قبل ملامستها",
}


_COVERAGE_AR = {"PARTIAL_WINDOW": "جزء من النافذة", "PARTIAL": "جزئية", "NONE": "لا بيانات", "GAPS": "فيها فجوات"}


def _t(v: Any) -> str:
    return escape(str(v), quote=False)


def _ltr(value: Any) -> str:
    return "\u2066" + str(value) + "\u2069"  # Telegram HTML does not accept bdi/dir markup


def _r(v: Any) -> str:
    try:
        return _ltr(f"{float(v):+.2f}R")
    except (TypeError, ValueError):
        return "—"


def _independent_lines(z: dict) -> list:
    """Owner decision 57319353: independent entry levels. Market facts only; no weights, no blended result."""
    out = ["", "<b>مستويات الدخول</b> (مستقلة، ليست نطاقاً)"]
    for lv in z.get("levels") or []:
        t = str(lv.get("first_touch_candle_open") or "")
        when = f" ({t[:10]} {t[11:16]} UTC)" if t else ""
        out.append(f"• المستوى {_t(lv.get('n'))} <code>{_t(lv.get('price'))}</code>: " + ("✅ لُمس" + when if lv.get("touched") else "لم يُلمس"))
    if z.get("weights") == "STATED":
        out.append("الأوزان: مذكورة في الرسالة")
    else:
        out.append("الأوزان: غير محددة في الرسالة · النتيجة المالية للدخول: غير محسومة (لا يُفترض تنفيذ الحجم كاملاً)")
    notes = []
    if str(z.get("market_used") or "").upper() == "SPOT":
        notes.append("سلسلة SPOT")
    if z.get("interval") and z.get("interval") != "1m":
        notes.append(f"الدقة {_t(z['interval'])}")
    if z.get("approximate"):
        notes.append("البيانات تقريبية")
    if notes:
        out.append("ℹ️ " + " · ".join(notes))
    return out


def _edge_lines(z: dict) -> list:
    """Owner decision 62228736 (register D27): the zone is ONE order at the first touched edge; result from the edge
    price only. Replaces the old independent-levels display for ranged posts."""
    out = ["", "<b>الدخول: المنطقة أمر واحد</b>"]  # result, not a work statement
    out.append(f"منطقة الدخول: <code>{_t(z.get('zone_low'))}</code> — <code>{_t(z.get('zone_high'))}</code> · حافة التنفيذ: <code>{_t(z.get('edge'))}</code>")
    if z.get("stop_close"):
        from capitalguard.application.services.stop_close_evidence import normalize_stop_close as _nsc
        _tf = _nsc(z["stop_close"]) or str(z["stop_close"]).lower()
        _nature = "إغلاق يومي" if _tf == "1d" else f"إغلاق شمعة {_tf.upper()}"
        out.append(f"وقف الخسارة كما كُتب: مشروط بـ{_nature} (لا يُفعَّل باللمس)"
                   + (f" · سعر الخروج عند الإغلاق <code>{_t(z['stop_exit_price'])}</code>" if z.get("stop_exit_price") else ""))
    row = (z.get("zones") or [{}])[0]
    st = row.get("state")
    if z.get("state") == "ALL_TARGETS_PASSED_AT_PUBLICATION":
        out.append("كل الأهداف كانت متجاوزة عند النشر: لا نتيجة ولا إلغاء بهدف متجاوز")
    elif z.get("state") == "MISSED":
        _cb = z.get("cancelled_by") or {}
        _when = str(_cb.get("time") or "")[:16].replace("T", " ")
        out.append("فاتت: بلغ السعر "
                   + (f"الهدف {_t(_cb.get('target'))} " if _cb.get("target") else "هدفاً ")
                   + "قبل لمس الحافة، أُلغي الأمر"
                   + (f" ({_when} UTC" + (f" · {_t(_cb.get('market'))}" if _cb.get("market") else "") + ")" if _when else ""))
    elif st == "FILLED":
        t = str(row.get("fill_time") or "")[11:16]
        out.append(f"✅ نُفّذ الأمر عند <code>{_t(row.get('fill_price'))}</code>" + (f" ({t} UTC)" if t else ""))
        _state = _STATE_AR.get(z.get('state'), _t(z.get('state')))
        _ev = str(z.get("evidence_to") or "")[:16].replace("T", " ")
        if z.get('state') == "ACTIVE" and _ev:
            _state += f" حتى آخر شمعة متاحة ({_ev} UTC)"
        out.append(f"الحالة: {_state}")
        if z.get("r_multiple") is not None:
            out.append(f"النتيجة: {_r(z.get('r_multiple'))} (وحدة R = مخاطرة المركز من سعر الحافة) ({z.get('costs_label_ar') or 'قبل الرسوم والتمويل والانزلاق — لم تُحتسب'})" + (" · تقسيم متساوٍ (غير منصوص في الرسالة)" if z.get("split_stated") is False else ""))
        else:
            try:
                open_pct = float(z.get("open_fraction") or 0) * 100
            except (TypeError, ValueError):
                open_pct = 0.0
            if z.get("realized_r") is not None and open_pct > 0 and not z.get("approximate"):
                _basis = ("سيناريو افتراضي بتقسيم متساوٍ (غير منصوص في الرسالة، خارج النتيجة الرسمية والمقام): "
                          if z.get("split_stated") is False else "المحقق: ")
                out.append(f"{_basis}{_r(z.get('realized_r'))} · جزء مفتوح {open_pct:.0f}% (بلا تقييم سوقي) ({z.get('costs_label_ar') or 'قبل الرسوم والتمويل والانزلاق — لم تُحتسب'})")
            elif z.get("split_stated") is False:
                out.append("النتيجة بوحدة R غير متاحة: نسب الإغلاق على الأهداف غير منصوصة في الرسالة")
            elif z.get("approximate"):
                out.append("النتيجة بوحدة R غير معروضة: البيانات تقريبية (دقة أكبر من 5 دقائق أو تغطية ناقصة)")
    elif st == "CANCELLED":
        why = _CANCEL_AR.get(row.get("cancel_reason"), "انتهت الصفقة قبل ملامسة الحافة")
        out.append(f"أُلغي الأمر ({why})")
    else:
        out.append("الحافة لم تُلمس بعد: التتبع مستمر بلا انتهاء آلي")   # owner 86489571: no automatic expiry
    notes = []
    for _ex in z.get("exceeded_targets") or []:
        notes.append(f"الهدف {_t(_ex.get('target'))} كان متجاوزاً عند النشر: استُبعد بلا ربح ولا إلغاء، "
                     f"وحصته {_t(_ex.get('share_pct'))}% لم تُعاد توزيعها")
    if z.get("residual_pct") not in (None, "0", "0.00", "0.0"):
        notes.append(f"المتبقي غير المخصص {_t(z.get('residual_pct'))}% كما كُتب، بلا تطبيع")
    if isinstance(z.get("close_stop_cancel"), dict):
        _cc = z["close_stop_cancel"]
        notes.append(f"أُلغي قبل الدخول: تحقق شرط إغلاق الوقف عند إغلاق <code>{_t(_cc.get('price'))}</code> (ليست فجوة افتتاح)")
    if z.get("gap_through_stop_no_entry"):
        gp, gt = z.get("gap_open_price"), str(z.get("gap_time") or "")[11:16]
        if z.get("gap_candle_index") in (0, None):
            notes.append("سعر بداية المحاكاة" + (f" <code>{_t(gp or z.get('reference_price'))}</code>" if (gp or z.get("reference_price")) else "") + " عند الوقف أو دونه: لم يدخل (الوقف يغلب)")
        else:
            notes.append("فجوة: فتحت الشمعة عند" + (f" <code>{_t(gp)}</code>" if gp else "") + (f" ({gt} UTC)" if gt else "") + " عند الوقف أو دونه قبل الدخول (الوقف يغلب)")
    if z.get("reference_unknown"):
        notes.append("سعر بداية المحاكاة غير معروف: اختيرت الحافة المتحفظة وقد يكون التنفيذ تقريبياً")
    if str(z.get("market_used") or "").upper() == "SPOT":
        notes.append("سلسلة SPOT")
    if z.get("interval") and z.get("interval") not in ("1m",):
        notes.append(f"الدقة {z['interval']}")
    if int(z.get("ambiguous_same_candle") or 0):
        notes.append("ترتيب الهدف والدخول داخل الشمعة نفسها غير محسوم (لم يُحتسب في تلك الشمعة)")
    if notes:
        out.append("ℹ️ " + " · ".join(notes))
    return out


def _scenario_lines(comparison: Any) -> list:
    if not isinstance(comparison, dict):
        return []
    lines = ["", "<b>سيناريوهات بديلة مستقلة</b> (لا تغيّر نتيجة الحافة)"]
    labels = {"FIRST": "الأول المكتوب", "MIDDLE": "المنتصف", "LAST": "الأخير المكتوب"}
    for row in comparison.get("scenarios") or []:
        case = labels.get(row.get("case"))
        if case is None:
            continue
        status = _STATE_AR.get(row.get("state"), "فات الدخول" if row.get("state") == "MISSED" else "غير قابل للتحقق")
        r = " · " + _r(row["r_multiple"]) if row.get("r_multiple") is not None else ""
        lines.append(f"• {case} <code>{_t(row.get('price'))}</code>: {status}{r}")
    span = comparison.get("r_range")
    if isinstance(span, dict):
        lines.append(f"المدى: {_r(span.get('low'))} إلى {_r(span.get('high'))} (R بمخاطرة المنتصف المشتركة)")
    else:
        lines.append("المدى غير قابل للتحقق على أساس سوقي مشترك مكتمل.")
    if comparison.get("evidence_to"):
        try:
            end = datetime.fromisoformat(str(comparison["evidence_to"]))
            if end.tzinfo is not None:
                stamp = _ltr(end.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"))
                lines.append(f"نهاية نافذة المقارنة: <code>{_t(stamp)}</code>")
        except (ValueError, TypeError):
            return lines
    return lines


def zones_lines(z: Any) -> list:
    if not isinstance(z, dict) or not z:
        return []
    if z.get("mode") == "INDEPENDENT_LEVELS" and z.get("status") == "OK":
        return _independent_lines(z)
    if z.get("mode") == "EDGE_ORDER" and z.get("status") == "OK":
        # Alternative scenarios reach the card only with verifiable values;
        # an unverifiable range is internal work, never a card line (defect د).
        _comp = z.get("scenario_comparison") or {}
        return _edge_lines(z) + (_scenario_lines(_comp) if isinstance(_comp.get("r_range"), dict) else [])
    _hdr = "<b>الدخول: المنطقة أمر واحد</b> (محاكاة: التنفيذ عند أول حافة تُلمس)" if z.get("mode") == "EDGE_ORDER" else "<b>الدخول من ثلاث مناطق</b> (محاكاة، أوزان متساوية (افتراض))"
    status = z.get("status")
    if status in ("UNAVAILABLE", "NO_DATA"):
        why = "لم تُحسب في هذه الدفعة (حد الجلب)" if z.get("reason") == "BUDGET" else "تعذّر حساب المناطق الآن (بيانات الأسعار غير متاحة)"
        if z.get("reason") == "NO_COMPLETE_CANDLE":
            why = "لا توجد شمعة مكتملة منذ وقت النشر بعد"
        if z.get("reason") == "SCALE_MISMATCH":
            why = "قد تكون سلسلة السعر بمقياس مختلف عن نطاق الدخول"
        return ["", _hdr, "ℹ️ " + why + "."]
    if status == "UNUSABLE":
        why = {"target_inside_range": "هدف داخل نطاق الدخول", "stop_inside_range": "وقف داخل نطاق الدخول"}.get(z.get("reason"))
        return ["", _hdr, "ℹ️ لم تُحسب المناطق: " + (why or "مستويات الصفقة لا تسمح بالحساب")]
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
            out.append(f"النتيجة: {_r(z.get('r_multiple'))} (وحدة R = مخاطرة المركز كاملاً عند المنتصف) ({z.get('costs_label_ar') or 'قبل الرسوم والتمويل والانزلاق — لم تُحتسب'})" + (" · تقسيم متساوٍ (غير منصوص في الرسالة)" if z.get("split_stated") is False else ""))
        elif z.get("realized_r") is not None and open_pct > 0 and not z.get("approximate"):
            out.append(f"المحقق: {_r(z.get('realized_r'))} · جزء مفتوح {open_pct:.0f}% (بلا تقييم سوقي) ({z.get('costs_label_ar') or 'قبل الرسوم والتمويل والانزلاق — لم تُحتسب'})" + (" · تقسيم متساوٍ (غير منصوص)" if z.get("split_stated") is False else ""))
        elif z.get("split_stated") is False:
            out.append("النتيجة بوحدة R غير متاحة: نسب الإغلاق على الأهداف غير منصوصة في الرسالة")
        elif z.get("approximate"):
            out.append("النتيجة بوحدة R غير معروضة: البيانات تقريبية (دقة أكبر من 5 دقائق أو تغطية ناقصة)")
    b = z.get("baselines") or {}
    if n and b and any(v.get("r_multiple") is not None for v in b.values()):
        out.append("مقارنة بسعر واحد: " + " · ".join(f"{_ZONE_AR[k]} {_r(b[k].get('r_multiple'))}" for k in ("UPPER", "MIDDLE", "LOWER") if k in b and b[k].get("r_multiple") is not None))
    notes = []
    if isinstance(z.get("close_stop_cancel"), dict):
        _cc = z["close_stop_cancel"]
        notes.append(f"أُلغي قبل الدخول: تحقق شرط إغلاق الوقف عند إغلاق <code>{_t(_cc.get('price'))}</code> (ليست فجوة افتتاح)")
    if z.get("gap_through_stop_no_entry"):
        gp, gt = z.get("gap_open_price"), str(z.get("gap_time") or "")[11:16]
        if z.get("gap_candle_index") in (0, None):
            notes.append("سعر بداية المحاكاة" + (f" <code>{_t(gp or z.get('reference_price'))}</code>" if (gp or z.get("reference_price")) else "") + " عند الوقف أو دونه: لم يدخل (الوقف يغلب)")
        else:
            notes.append("فجوة: فتحت الشمعة عند" + (f" <code>{_t(gp)}</code>" if gp else "") + (f" ({gt} UTC)" if gt else "") + " عند الوقف أو دونه قبل أي دخول (الوقف يغلب)")
    if z.get("reference_unknown"):
        notes.append("سعر بداية المحاكاة غير معروف: الدخول يُحتسب عند مستواه نفسه وقد يكون تقريبياً")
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
