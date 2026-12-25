"""Arabic measurement card: numbers from the engine only. No success/failure headline; missing data is stated as such."""
from __future__ import annotations

from datetime import datetime, timezone
from html import escape
from typing import Any, Mapping, Sequence
from capitalguard.interfaces.telegram.leverage_text import valid_leverage

_STATUS = {
    "CLOSED_STOP": "أُغلقت عند وقف الخسارة",
    "CLOSED_TARGETS": "أُغلقت بتحقيق كل الأهداف",
    "OPEN": "ما زالت مفتوحة عند نهاية النافذة",
    "NOT_ENTERED": "لم يصل السعر إلى الدخول",
    "STOP_BEFORE_ENTRY": "أُبطل الدخول: وصل السعر إلى الوقف قبل تنفيذ الدخول، فلم تُفتح الصفقة",
}
_REASONS = {
    "NO_COMPLETED_CANDLE": "لا توجد شمعة مكتملة منذ وقت النشر بعد؛ أعد توجيه الرسالة بعد إغلاق الشمعة التالية",
    "PROVIDER_ERROR": "تعذر جلب بيانات السوق من المزود",
    "PARTIAL_COVERAGE": "تغطية البيانات للنافذة جزئية",
}


def _hm(iso: Any) -> str:
    try:
        from zoneinfo import ZoneInfo
        return datetime.fromisoformat(str(iso)).astimezone(ZoneInfo("Asia/Aden")).strftime("%m-%d %H:%M")
    except Exception:
        return "وقت غير مثبت"


def _dur(minutes: Any) -> str:
    if minutes is None:
        return "غير محسوبة"
    m = int(minutes)
    d, rem = divmod(m, 1440)
    h, mm = divmod(rem, 60)
    return " ".join(p for p in (f"{d} يوم" if d else "", f"{h} ساعة" if h else "", f"{mm} دقيقة" if mm or not (d or h) else "") if p)


def _n(value: Any, suffix: str = "", signed: bool = False) -> str:
    if value is None:
        return "غير محسوب"
    try:
        v = float(value)
    except (TypeError, ValueError):
        return "غير محسوب"
    return f"{v:+.2f}{suffix}" if signed else f"{v:.2f}{suffix}"


def unavailable_card(header: str, reason_code: str) -> str:
    return "\n".join([header, "", f"<b>البيانات غير متاحة:</b> {escape(_REASONS.get(reason_code, 'السبب غير محدد'))}"])


_VERDICT = {"AGREE": "✅ متوافق في الاتجاه مع ادعاء المصدر", "DIFFER": "⚠️ يختلف عن ادعاء المصدر", "UNVERIFIABLE": "❔ لا يمكن التحقق"}
_VERDICT_WHY = {
    "NO_STATED_RESULT": "المصدر لم يذكر نتيجة", "NO_MEASUREMENT": "لا قياس متاح", "AMBIGUOUS_ORDER": "ترتيب الأحداث داخل شمعة غير قابل للتحقق",
    "ENTRY_NOT_REACHED": "السعر لم يصل إلى الدخول", "TARGET_COUNT": "عدد الأهداف المتحققة مختلف", "SAME_OUTCOME": "النتيجة نفسها",
    "SAME_DIRECTION": "الاتجاه نفسه: ربح", "SAME_DIRECTION_PART": "الاتجاه نفسه: ربح (الجزء المحقق فقط)", "SAME_DIRECTION_LOSS": "الاتجاه نفسه: خسارة",
    "PARTIAL_COVERAGE": "تغطية جزئية", "ENTRY_UNCERTAIN": "الدخول أو ترتيب الأحداث غير مؤكد (انظر التحذيرات)", "LOSS_VS_OPEN": "الصفقة ما زالت مفتوحة عندنا", "STATED_NOT_COMPARABLE": "النتيجة المذكورة في المصدر لا تُقارن بنتيجة المحاكاة", "CLAIM_MAGNITUDE_SIGN_DIFFER": "إشارة النتيجة المقاسة تخالف مقدار الادعاء",
}
_CLAIM_WORD = {"STOP": "وقف الخسارة", "TARGETS": "تحقق الأهداف", "OPEN": "مفتوحة", "PROFIT": "ربح", "LOSS": "خسارة", "ZERO": "صفر"}


def _claim_tail(why: str) -> str:
    if why in _VERDICT_WHY:
        return _VERDICT_WHY[why]
    parts = why.split("_")  # CLAIM_<x>_MEASURED_<y>
    if len(parts) == 4 and parts[0] == "CLAIM" and parts[2] == "MEASURED":
        return f"المذكور في المصدر: {_CLAIM_WORD.get(parts[1], '—')} · المقاس عندنا: {_CLAIM_WORD.get(parts[3], '—')}"
    return ""


_CAVEAT_LINES = {
    "PARTIAL_COVERAGE": "⚠️ تغطية بيانات السوق جزئية: قد تكون أحداث ناقصة في النافذة، فالقياس قد لا يكون كاملاً",
    "UNVERIFIABLE_ORDER": "⚠️ الإغلاق المالي حُسم، لكن تعذر التحقق الكامل من ترتيب الصفقات اللحظية داخل بعض الشموع.",
    "ACTIVATION_RISK": "⚠️ قد تكون فجوة في البيانات أخفت لمس سعر الدخول؛ النتيجة غير مؤكدة.",
    "TRUNCATED_NOT_ACTIVATED": "⚠️ لم يُلمس سعر الدخول ضمن البيانات المتاحة، والتغطية جزئية: النتيجة قد تتغير.",
    "TRUNCATED_WHILE_ACTIVE": "⚠️ النتيجة غير نهائية: البيانات انتهت قبل إغلاق الصفقة.",
    "DAY_ZERO_INCOMPLETE": "⚠️ بيانات يوم النشر غير مكتملة: الشموع المتاحة لا تغطي فترة ما بعد النشر كاملة؛ القياس قد لا يكون كاملاً.",
}


def _caveat_lines(caveats) -> list[str]:
    return [_CAVEAT_LINES[c] for c in caveats if c in _CAVEAT_LINES]


def measurement_card(m: Mapping[str, Any], *, header: str | None = None, series_label: str | None = None,
                     data_line: str | None = None, verdict: tuple[str, str] | None = None,
                     caveats: tuple = (), stated_pct: str | None = None, leverage: Any = None,
                     shares: Sequence[float] | None = None, claim_comparison: dict | None = None,
                     stop_condition: Any = None, market_price: Mapping[str, Any] | None = None,
                     detail: bool = True) -> str:
    """The Telegram renderer of the single Core result card (PR B, stage 6 axes).
    All result semantics come from the model in result_card_service; this
    function only formats Arabic text. ``detail=False`` is the clean main
    card: methodology (MFE/MAE, candles, ambiguity) stays behind
    «فتح التحليل»."""
    from capitalguard.application.services.result_card_service import measurement_card_model
    model = measurement_card_model(m, shares=shares, verdict=verdict, stated_pct=stated_pct, caveats=caveats,
                                   series_label=series_label, data_line=data_line, leverage=leverage, header=header,
                                   claim_comparison=claim_comparison, stop_condition=stop_condition,
                                   market_price=market_price)
    return render_result_card(model, detail=detail)


def render_result_card(model: Mapping[str, Any], *, detail: bool = True) -> str:
    """Arabic Telegram rendering of the Core result-card model. One renderer for every surface:
    there is no channel variant and no line dropping - the simulation card this renders is a
    private surface, and model['privacy'] records that marking only."""
    lines = []
    lines = ([model.get("header")] if model.get("header") else []) + lines
    status = model["lifecycle"]
    # Stage 6: general first, then the four axes by name. No internal codes.
    if model.get("summary_ar"):
        lines.append(f"<b>{escape(str(model['summary_ar']))}</b>")
    status_line = f"الحالة: {_STATUS.get(status, 'حالة غير مصنفة في السجل')}"
    if status == "OPEN" and model.get("complete") is True:
        status_line += " · اكتمل تحقق كامل الحصص في المحاكاة"
    lines += [status_line]
    if status in {"NOT_ENTERED", "STOP_BEFORE_ENTRY"}:
        lines.extend(_caveat_lines(model.get("caveats") or ()))
        return "\n".join(lines)
    availability = model["availability"]
    if model.get("pnl_undecided"):
        # Multi-leg entry with no stated weights: no aggregate financial result exists. Never print a P/L that
        # contradicts the "undecided" line; the number shown is the first touched level only (Waffar #24).
        lines.append(f"الربح/الخسارة: غير محسومة (أوزان المستويات غير مذكورة في المصدر) · أول مستوى لُمس وحده: <code>{_n(model.get('value'), '%', True)}</code> · <code>{_n(model.get('r_value'), 'R', True)}</code> ({model.get('costs_label_ar')})")
    elif availability in {"MEASURED", "PARTIAL_REALIZED_ONLY"}:
        # B: the result and its basis, second. The close reason is stated separately from the sign.
        result_line = f"الربح/الخسارة: \u2066<code>{_n(model.get('value'), '%', True)}</code>\u2069 · \u2066<code>{_n(model.get('r_value'), 'R', True)}</code>\u2069"
        if model.get("r_partial"):
            result_line += " (الجزء المحقق فقط)"
        if model.get("close_reason_ar") and model["close_reason"] not in {"OPEN", "NOT_ENTERED"}:
            result_line += f" · {model['close_reason_ar']}"
        if model.get("costs_label_ar"):
            result_line += f" ({model['costs_label_ar']})"
        lines.append(result_line)
        if model.get("denominator") == 1:
            lines.append("المقام: توصية واحدة بنتيجة مقاسة")
        if model.get("residual_pct") not in (None, "0.00") and model.get("r_partial"):
            lines.append(f"المتبقي: <code>{model['residual_pct']}%</code> من المركز الأصلي (مفتوح، غير محسوم)")
        elif model.get("unallocated_pct") not in (None, "0.00"):
            lines.append(f"غير موزّع: <code>{model['unallocated_pct']}%</code> من المركز بلا تخصيص موثق في المصدر")
    else:
        # No invented number: the availability itself is the result line, with its exact reason.
        lines.append(f"الربح/الخسارة: {model['availability_ar']}")
    for w in model.get("warnings") or []:
        if str(w).startswith("⚠️"):
            lines.append(str(w))
    _dist = (model.get("axes") or {}).get("distribution") or {}
    if _dist.get("basis_ar"):
        lines.append(str(_dist["basis_ar"]))
    if _dist.get("residual_pct") not in (None, "0.00", "0.0"):
        lines.append(f"المتبقي: <code>{escape(str(_dist['residual_pct']))}%</code> من المركز الأصلي")
    if _dist.get("unallocated_pct") not in (None, "0.00", "0.0"):
        lines.append(f"غير مخصص: <code>{escape(str(_dist['unallocated_pct']))}%</code> بلا تخصيص موثق في المصدر")
    _scenario = model.get("equal_split_scenario")
    if isinstance(_scenario, Mapping) and _scenario.get("pnl_pct") is not None:
        lines.append(
            f"سيناريو منفصل بتوزيع متساوٍ افتراضي: <code>{_n(_scenario.get('pnl_pct'), '%', True)}</code>"
            f" · <code>{_n(_scenario.get('r_multiple'), 'R', True)}</code>"
            " (افتراض النظام، خارج النتيجة الرسمية والمقام)")
    _est = model.get("estimated_r")
    if isinstance(_est, Mapping) and _est.get("value") is not None:
        lines.append(f"R تقديري من المستوى الأول: <code>{_n(_est.get('value'), 'R', True)}</code> (تقديري، خارج المقام الرسمي)")
    if model.get("stop_condition_ar"):
        lines.append(str(model["stop_condition_ar"]))
    _mp = model.get("market_price")
    if isinstance(_mp, Mapping) and _mp.get("price") is not None:
        _market_ar = {"SPOT": "فوري Spot", "FUTURES": "العقود الآجلة Futures"}.get(
            str(_mp.get("market") or "").upper(), "سعر تجميعي")
        lines.append(
            f"سعر السوق: {escape(str(_mp.get('symbol') or ''))} · {_market_ar} · "
            f"<code>{escape(str(_mp['price']))}</code> · المصدر {escape(str(_mp.get('source') or 'مصدر غير مثبت'))}"
            f" · وقت الرصد {escape(_hm(_mp.get('observed_at')))} بتوقيت عدن")
    _lev = valid_leverage(model.get("leverage"))
    _pnl = float(model["value"]) if _lev and _n(model.get("value")) != "—" and not model.get("pnl_undecided") and availability in {"MEASURED", "PARTIAL_REALIZED_ONLY"} else None
    if _pnl is not None:
        lines.append(f"على الهامش ({_lev}x، قبل الرسوم والتمويل): <code>{_n(_pnl * _lev, '%', True)}</code> (الرافعة كما ذُكرت في المنشور؛ العائد أعلاه سعري بلا رافعة)")
    if model.get("planned_rr") is not None:
        lines.append(f"العائد مقابل المخاطرة المخطط (حتى آخر هدف، أي كم ضعف مسافة الوقف): <code>{_n(model.get('planned_rr'), 'R')}</code> · المتحقق: <code>{_n(model.get('r_value'), 'R', True)}</code>")
    if model.get("entry_levels"):
        legs = " · ".join(
            f"دخول {i}: <code>{escape(str(leg.get('price')))}</code> بحصة {escape(str(leg.get('weight_pct')))}%"
            + (f" (نُفّذ عند <code>{escape(str(leg.get('fill_price')))}</code>)"
               if leg.get("filled") and leg.get("fill_price")
               and str(leg.get("fill_price")) != str(leg.get("price"))
               else " (نُفّذ)" if leg.get("filled") else " (لم يُنفّذ)")
            for i, leg in enumerate(model["entry_levels"], 1))
        _funded = model.get("funded_pct")
        lines.append(f"الدخول الموزون: {legs}" + (
            f" · المموّل <code>{escape(str(_funded))}%</code> من المركز المخطط"
            if _funded is not None else ""))
    if model.get("entry_planned") and model.get("entry_price") and str(model["entry_planned"]) != str(model["entry_price"]):
        lines.append(f"الدخول: المكتوب <code>{escape(str(model['entry_planned']))}</code> · المنفذ <code>{escape(str(model['entry_price']))}</code>")
    lines.append(f"المدة من الدخول: <code>{_dur(model.get('duration_min'))}</code> · الوصول للدخول بعد <code>{_dur(model.get('time_to_entry_min'))}</code> من النشر")
    lines += ["", "<b>الأحداث (من المحاكاة، بتوقيت عدن):</b>"]
    for e in model.get("timeline") or []:
        name = {"ENTRY": "🚪 الدخول", "ENTRY2": "🚪 الدخول الثاني", "SL": "🛑 وقف الخسارة"}.get(e["event"], f"🎯 {e['event']}")
        planned_tag = " (سعر مخطط)" if e.get("planned") else ""
        lines.append(f"{_hm(e.get('time'))} {name} <code>{escape(str(e.get('price') or 'سعر غير مثبت'))}</code>{planned_tag}")
    if model.get("targets"):
        lines += ["", "<b>الأهداف:</b>"]
        for t in model["targets"]:
            mark = f"✅ بعد {_dur(t.get('minutes_from_entry'))}" if t.get("hit") else "⏳ لم يُلمس"
            share = f" · الحصة {t['share_pct']}%" if t.get("share_pct") is not None else ""
            planned_tag = " (سعر مخطط)" if t.get("planned") else ""
            lines.append(f"الهدف {t['n']} \u2066TP{t['n']}\u2069 <code>{escape(str(t['level']))}</code> ({_n(t.get('planned_pct'), '%', True)} · {_n(t.get('planned_r'), 'R', True)}){share} {mark}{planned_tag}")
    if model.get("targets_renumbered"):
        lines.append("ℹ️ بعض الأهداف في المصدر بلا سعر أو مكررة؛ تُرقَّم الأهداف أعلاه بعد استبعادها")
    if not detail:
        lines += ["", "التفاصيل والمنهج خلف «فتح التحليل»."]
    elif model.get("candles_used"):
        lines += ["", f"أقصى صعود لصالح الصفقة قبل إغلاقها (أفضل نقطة وصلها السعر في اتجاهها، تقريبي ويشمل شمعة الدخول): <code>{_n(model.get('mfe_pct'), '%')}</code> · <code>{_n(model.get('mfe_r'), 'R')}</code> ({_hm(model.get('mfe_time'))} بتوقيت عدن)",
                  f"أقصى تراجع ضد الصفقة أثناء حياتها (أسوأ نقطة وصلها السعر عكس اتجاهها): <code>{_n(model.get('mae_pct'), '%')}</code> · <code>{_n(model.get('mae_r'), 'R')}</code> ({_hm(model.get('mae_time'))} بتوقيت عدن)"]
        try:
            _over = float(model.get("mae_r")) > 1.0001
        except (TypeError, ValueError):
            _over = False
        if _over:
            lines.append("ℹ️ أقصى التراجع أكبر من مسافة الوقف (أكثر من 1R): قياس تراجع فقط، لا يثبت طبيعة الوقف ولا شرط إغلاقه")
    else:
        pass  # F: no permanent «غير متاحة» box; absence is not a section.
    if model.get("time_to_first_target_min") is not None:
        lines.append(f"الوصول لأول هدف بعد: <code>{_dur(model.get('time_to_first_target_min'))}</code>")
    if detail and model.get("ambiguity_count"):
        lines.append(f"أحداث غير قابلة للترتيب: <code>{int(model['ambiguity_count'])}</code>")
    if model.get("verdict"):
        kind, why = model["verdict"]
        tail = _claim_tail(why)
        lines.append(f"<b>الادعاء مقابل القياس:</b> ما ادّعاه المصدر قورن بما قيس عندنا من أحداث السوق: {_VERDICT.get(kind, 'حكم غير مصنف')}" + (f" ({escape(tail)})" if tail else ""))
        if model.get("declared_pct") is not None:
            lines.append(f"النتيجة المعلنة في المصدر: <code>{_n(model.get('declared_pct'), '%', True)}</code> · نتيجة المحاكاة (بنسب الإغلاق المذكورة): <code>{_n(model.get('value'), '%', True)}</code> (رقمان منفصلان؛ لا يُدمجان)")
        _cmp = model.get("claim_comparison") or {}
        if _cmp:
            _ev = {"AGREE": "الحدث متوافق", "DIFFER": "الحدث مختلف", "UNVERIFIABLE": "الحدث غير قابل للتحقق"}.get(_cmp.get("event_verdict"), "الحدث غير مصنف")
            _mag = {"AGREE": "المقدار متوافق ضمن التسامح المعلن", "DIFFER": "المقدار مختلف", "UNVERIFIABLE": "المقدار غير قابل للتحقق"}.get(_cmp.get("magnitude_verdict"), "المقدار غير مصنف")
            _ev_tail = _claim_tail(str(_cmp.get("event_reason") or ""))
            _mag_tail = ("لم يثبت أن نسبة المصدر عائد سعري بلا رافعة كأساس قياسنا"
                         if _cmp.get("magnitude_reason") == "BASIS_UNPROVEN_LEVERAGE_OR_PRICE" else "")
            lines.append(f"حكم الحدث: {_ev}" + (f" ({escape(_ev_tail)})" if _ev_tail else "")
                         + f" · حكم المقدار: {_mag}" + (f" ({escape(_mag_tail)})" if _mag_tail else "")
                         + (f" (الفرق <code>{_n(_cmp.get('difference_pp'), '%', True)}</code>، التسامح ±{_n(_cmp.get('tolerance_pp'), '%')})"
                            if _cmp.get("difference_pp") is not None else ""))
            for _c in _cmp.get("contributions") or []:
                lines.append(f"مساهمة {_c.get('target')}: حصة <code>{_n(_c.get('share_pct'), '%')}</code> عند "
                             f"<code>{escape(str(_c.get('exit_price')))}</code> = <code>{_n(_c.get('contribution_pct'), '%', True)}</code>")
    lines.extend(_caveat_lines(model.get("caveats") or ()))
    if model.get("ambiguous"):
        lines.append("⚠️ شمعة واحدة لمست الوقف وهدفًا: ترتيب الحدث داخلها غير قابل للتحقق")
    if status == "OPEN":
        _res = model.get("residual_pct")
        _tail = f"نشطة · المحقّق <code>{_n(model.get('value'), '%', True)}</code>"
        if _res not in (None, "0.00", "0.0", 0):
            _tail += f" · المتبقي <code>{escape(str(_res))}%</code> مفتوح"
        lines += ["", _tail]
    return "\n".join(lines)
