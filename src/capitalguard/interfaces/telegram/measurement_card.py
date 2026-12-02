"""Arabic measurement card: numbers from the engine only. No success/failure headline; missing data is stated as such."""
from __future__ import annotations

from datetime import datetime, timezone
from html import escape
from typing import Any, Mapping

_STATUS = {
    "CLOSED_STOP": "أُغلقت عند وقف الخسارة",
    "CLOSED_TARGETS": "أُغلقت بتحقيق كل الأهداف",
    "OPEN": "ما زالت مفتوحة عند نهاية النافذة",
    "NOT_ENTERED": "لم يصل السعر إلى الدخول",
}
_REASONS = {
    "NO_COMPLETED_CANDLE": "لا توجد شمعة مكتملة منذ وقت النشر بعد؛ أعد توجيه الرسالة بعد إغلاق الشمعة التالية",
    "PROVIDER_ERROR": "تعذر جلب بيانات السوق من المزود",
    "PARTIAL_COVERAGE": "تغطية البيانات للنافذة جزئية",
}


def _hm(iso: Any) -> str:
    try:
        return datetime.fromisoformat(str(iso)).astimezone(timezone.utc).strftime("%m-%d %H:%M")
    except (TypeError, ValueError):
        return "—"


def _dur(minutes: Any) -> str:
    if minutes is None:
        return "—"
    m = int(minutes)
    d, rem = divmod(m, 1440)
    h, mm = divmod(rem, 60)
    return " ".join(p for p in (f"{d}ي" if d else "", f"{h}س" if h else "", f"{mm}د" if mm or not (d or h) else "") if p)


def _n(value: Any, suffix: str = "", signed: bool = False) -> str:
    if value is None:
        return "—"
    try:
        v = float(value)
    except (TypeError, ValueError):
        return "—"
    return f"{v:+.2f}{suffix}" if signed else f"{v:.2f}{suffix}"


def unavailable_card(header: str, reason_code: str) -> str:
    return "\n".join([header, "", f"<b>البيانات غير متاحة:</b> {escape(_REASONS.get(reason_code, 'السبب غير محدد'))}"])


_VERDICT = {"AGREE": "✅ يتوافق مع ادعاء المصدر", "DIFFER": "⚠️ يختلف عن ادعاء المصدر", "UNVERIFIABLE": "❔ لا يمكن التحقق"}
_VERDICT_WHY = {
    "NO_STATED_RESULT": "المصدر لم يذكر نتيجة", "NO_MEASUREMENT": "لا قياس متاح", "AMBIGUOUS_ORDER": "ترتيب الأحداث داخل شمعة غير قابل للتحقق",
    "ENTRY_NOT_REACHED": "السعر لم يصل إلى الدخول", "TARGET_COUNT": "عدد الأهداف المتحققة مختلف", "SAME_OUTCOME": "النتيجة نفسها",
    "SAME_DIRECTION": "الاتجاه نفسه: ربح", "STATED_NOT_COMPARABLE": "النتيجة المذكورة في المصدر لا تُقارن بنتيجة المحاكاة",
}
_CLAIM_WORD = {"STOP": "وقف الخسارة", "TARGETS": "تحقق الأهداف", "OPEN": "مفتوحة", "PROFIT": "ربح", "LOSS": "خسارة"}


def _claim_tail(why: str) -> str:
    if why in _VERDICT_WHY:
        return _VERDICT_WHY[why]
    parts = why.split("_")  # CLAIM_<x>_MEASURED_<y>
    if len(parts) == 4 and parts[0] == "CLAIM" and parts[2] == "MEASURED":
        return f"المذكور في المصدر: {_CLAIM_WORD.get(parts[1], '—')} · المقاس عندنا: {_CLAIM_WORD.get(parts[3], '—')}"
    return ""


def measurement_card(m: Mapping[str, Any], *, header: str | None = None, series_label: str | None = None,
                     data_line: str | None = None, verdict: tuple[str, str] | None = None,
                     partial_coverage: bool = False) -> str:
    lines = [header] if header else []
    if series_label:
        lines.append(f"السلسلة: {escape(series_label)}")
    status = str(m.get("status") or "")
    lines += [f"<b>القياس:</b> {_STATUS.get(status, '—')}"]
    if status == "NOT_ENTERED":
        return "\n".join(lines)
    lines.append(f"الربح/الخسارة: <code>{_n(m.get('pnl_pct'), '%', True)}</code> · <code>{_n(m.get('r_multiple'), 'R', True)}</code>"
                 + (" (الجزء المحقق فقط)" if m.get("pnl_note") == "REALIZED_PART_ONLY" else "")
                 + ("" if m.get("pnl_pct") is not None else " (توزيع الإغلاق غير مذكور في المصدر)"))
    if m.get("planned_rr") is not None:
        lines.append(f"R:R المخطط (حتى آخر هدف): <code>{_n(m.get('planned_rr'), 'R')}</code> · المتحقق: <code>{_n(m.get('r_multiple'), 'R', True)}</code>")
    lines.append(f"المدة من الدخول: <code>{_dur(m.get('duration_min'))}</code> · الوصول للدخول بعد <code>{_dur(m.get('time_to_entry_min'))}</code> من النشر")
    lines += ["", "<b>الأحداث (UTC):</b>"]
    for e in m.get("timeline") or []:
        name = {"ENTRY": "🚪 الدخول", "SL": "🛑 وقف الخسارة"}.get(e["event"], f"🎯 {e['event']}")
        lines.append(f"{_hm(e.get('time'))} {name} <code>{escape(str(e.get('price') or '—'))}</code>")
    if m.get("targets"):
        lines += ["", "<b>الأهداف:</b>"]
        for t in m["targets"]:
            mark = f"✅ بعد {_dur(t.get('minutes_from_entry'))}" if t.get("hit") else "⏳ لم يُلمس"
            lines.append(f"TP{t['n']} <code>{escape(str(t['level']))}</code> ({_n(t.get('planned_pct'), '%', True)} · {_n(t.get('planned_r'), 'R', True)}) {mark}")
    if m.get("candles_used"):
        lines += ["", f"أقصى ربح غير محقق MFE: <code>{_n(m.get('mfe_pct'), '%')}</code> · <code>{_n(m.get('mfe_r'), 'R')}</code> ({_hm(m.get('mfe_time'))})",
                  f"أقصى تراجع MAE: <code>{_n(m.get('mae_pct'), '%')}</code> · <code>{_n(m.get('mae_r'), 'R')}</code> ({_hm(m.get('mae_time'))})"]
    else:
        lines += ["", "MFE/MAE: غير متاحة (لا شموع محفوظة لهذه النافذة)"]
    if m.get("time_to_first_target_min") is not None:
        lines.append(f"الوصول لأول هدف بعد: <code>{_dur(m.get('time_to_first_target_min'))}</code>")
    if m.get("ambiguity_count"):
        lines.append(f"أحداث غير قابلة للترتيب: <code>{int(m['ambiguity_count'])}</code>")
    if verdict:
        kind, why = verdict
        tail = _claim_tail(why)
        lines.append(f"<b>الادعاء مقابل القياس:</b> {_VERDICT.get(kind, '—')}" + (f" ({escape(tail)})" if tail else ""))
    if data_line:
        lines.append(f"<i>{escape(data_line)}</i>")
    if partial_coverage:
        lines.append("⚠️ تغطية بيانات السوق جزئية: قد تكون أحداث ناقصة في النافذة، فالقياس قد لا يكون كاملاً")
    if m.get("ambiguous"):
        lines.append("⚠️ شمعة واحدة لمست الوقف وهدفًا: ترتيب الحدث داخلها غير قابل للتحقق")
    lines.append("<i>بدون رسوم أو انزلاق. الأرقام من محرك المحاكاة وليست من نموذج ذكاء اصطناعي.</i>")
    return "\n".join(lines)
