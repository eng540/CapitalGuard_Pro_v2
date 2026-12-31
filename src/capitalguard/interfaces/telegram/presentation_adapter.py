"""Pure Telegram presentation models for forwarded-signal intake.

This module deliberately contains no persistence, parsing, routing, market, or
lifecycle logic. It translates already-authorized Core read data into safe
Telegram text and keyboard models.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from enum import Enum
from html import escape
from typing import Any, Callable, Mapping, Sequence

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from capitalguard.application.display_presentation import (
    direction_label_ar, display_ref_or_unavailable, reason_label_ar, status_label_ar,
)
from ..formatting.arabic_user_copy import REPLAY_COVERAGE, replay_coverage_label, replay_event_label
from .financial_timeline import format_financial_replay_result
from capitalguard.infrastructure.observability.swallow import log_swallowed as _log_swallowed
import logging

log = logging.getLogger(__name__)


class VisualCardState(str, Enum):
    COMPLETE = "CARD_COMPLETE"
    INCOMPLETE = "CARD_INCOMPLETE"
    UNAVAILABLE = "CARD_UNAVAILABLE"


class CardAction(str, Enum):
    ACCEPT_LIVE_REVIEW = "ACCEPT_LIVE_REVIEW"
    IMPORT_HISTORICAL = "IMPORT_HISTORICAL"
    TRACK_ONLY = "TRACK_ONLY"
    RECOVER_REVIEW = "RECOVER_REVIEW"
    EDIT = "EDIT"
    COMPLETE_DATA = "COMPLETE_DATA"
    ACCEPT_TEXT = "ACCEPT_TEXT"
    ACCEPT_IMAGE = "ACCEPT_IMAGE"
    MANUAL_ENTRY = "MANUAL_ENTRY"
    RETRY = "RETRY"
    PROVIDE_SOURCE = "PROVIDE_SOURCE"
    DISMISS = "DISMISS"
    WATCH = "WATCH"
    PERSONAL = "PERSONAL"
    COMPLETE_SIM = "COMPLETE_SIM"


@dataclass(frozen=True)
class TelegramCardView:
    """Presentation-only result consumed by a Telegram handler."""

    text: str
    reply_markup: InlineKeyboardMarkup | None
    visual_state: VisualCardState
    actions: tuple[str, ...] = ()


@dataclass(frozen=True)
class BatchSummaryView:
    """Presentation-only summary for a transport/import batch."""

    text: str
    reply_markup: InlineKeyboardMarkup | None
    actions: tuple[str, ...] = ()


_ACTION_LABELS: dict[str, str] = {
    CardAction.ACCEPT_LIVE_REVIEW.value: "تأكيد المراجعة الحية",
    CardAction.IMPORT_HISTORICAL.value: "المحاكاة التاريخية",
    CardAction.TRACK_ONLY.value: "تتبع فقط",
    CardAction.RECOVER_REVIEW.value: "استعادة للمراجعة",
    CardAction.EDIT.value: "بطاقة يدوية موثقة",
    CardAction.COMPLETE_DATA.value: "إكمال البيانات",
    CardAction.ACCEPT_TEXT.value: "اعتماد النص",
    CardAction.ACCEPT_IMAGE.value: "اعتماد الصورة",
    CardAction.MANUAL_ENTRY.value: "إدخال يدوي",
    CardAction.RETRY.value: "إعادة المحاولة",
    CardAction.PROVIDE_SOURCE.value: "إثبات المصدر",
    CardAction.DISMISS.value: "إلغاء",
    CardAction.WATCH.value: "مراقبة فقط (خارج محفظتي)",
    CardAction.COMPLETE_SIM.value: "إكمال المحاكاة الآن",
    CardAction.PERSONAL.value: "صفقة شخصية في محفظتي",
}

_INTERNAL_FIELDS = {
    "batch_id",
    "claim_status",
    "receipt_id",
    "replay_gate",
    "replay_gate_reasons",
    "temporal_route",
    "temporal_mode",
    "reason_codes",
    "source_uri",
    "correlation_id",
}


_KNOWN_REPLAY_STATUSES = {"NOT_MATERIALIZED", "ALREADY_REGISTERED", "BLOCKED", "REVIEW_REQUIRED", "REPLAY_PENDING", "FAILED", "REPLAY_FAILED", "PROGRESSION_FAILED", "PROVIDER_UNAVAILABLE", "PARTIAL_WINDOW", "PARTIAL"}


def _simulation_start_line(replay: dict) -> str:
    """Where the simulation started and why: the time the message states, or the forward time."""
    source = str(replay.get("decision_time_source") or "").upper()
    stamp = replay.get("decision_timestamp")
    if source not in {"TEXT_POSTED", "FORWARD"} or not stamp:
        return ""
    label = "من وقت مذكور في نص الرسالة لعدم توفر وقت تيليجرام" if source == "TEXT_POSTED" else "من وقت الرسالة الأصلية في تيليجرام"
    return f"🕒 بداية المحاكاة: {_source_time_text(stamp)} ({label})"


def _partial_reason_line(replay: dict) -> str:
    """One specific Arabic reason for a replay that has no final result. Never the generic 'not finished' line."""
    if str(replay.get("status") or "").upper() == "REVIEW_REQUIRED" or str(replay.get("materialization_status") or "").upper() == "BLOCKED":
        _reason = str(replay.get("reason") or "")
        _named = {
            "AUTO_PROGRESS_BLOCKED:SEMANTIC_REVIEW_REQUIRED": "لا محاكاة بعد: القراءة لم تجتز فحص مطابقة القيم للنص (حقل ناقص أو متعارض في القراءة)؛ القيم المقروءة أعلاه محفوظة وتحتاج مراجعة أو إعادة إرسال.",
            "AUTO_PROGRESS_BLOCKED:SINGLE_TRUTH_REVIEW_REQUIRED": "لا محاكاة بعد: القراءة الموحدة تحتاج مراجعة قبل المحاكاة؛ القيم المقروءة أعلاه محفوظة.",
            "AUTO_PROGRESS_BLOCKED:DRAFT_NOT_FOUND": "لا محاكاة بعد: لم تُبنَ مسودة توصية من هذه الرسالة؛ الاستخراج محفوظ.",
            "AUTO_PROGRESS_BLOCKED:REVISION_NOT_FOUND": "لا محاكاة بعد: لم يُربط نص الرسالة بسجلها؛ الاستخراج محفوظ.",
            "AUTO_PROGRESS_BLOCKED:CANDIDATE_CONFLICT": "لا محاكاة بعد: قيم متعارضة في القراءة؛ الاستخراج محفوظ ويحتاج مراجعة.",
            "AUTO_PROGRESS_BLOCKED:DRAFT_REJECTED": "لا محاكاة بعد: مسودة هذه الرسالة مرفوضة في المراجعة؛ الاستخراج محفوظ ولا يُحاكى إلا بتصحيح موثق.",
            "AUTO_PROGRESS_BLOCKED:DRAFT_SUPERSEDED": "لا محاكاة بعد: مسودة هذه الرسالة مستبدلة أو ملغاة بسجل أحدث؛ الاستخراج محفوظ.",
            "AUTO_PROGRESS_BLOCKED:DRAFT_REVIEW_REQUIRED": "لا محاكاة بعد: مسودة هذه الرسالة في حالة مراجعة غير محسومة؛ الاستخراج محفوظ ويحتاج مراجعة.",
            "AUTO_PROGRESS_BLOCKED:CANDIDATE_PROVENANCE_INCOMPLETE": "لا محاكاة بعد: سلسلة إثبات قيم القراءة غير مكتملة؛ الاستخراج محفوظ ويحتاج مراجعة.",
            "AUTO_PROGRESS_BLOCKED:CANDIDATE_REVIEW_REQUIRED": "لا محاكاة بعد: بعض قيم القراءة بانتظار مراجعة؛ الاستخراج محفوظ.",
            "AUTO_PROGRESS_BLOCKED:EVIDENCE_NOT_CREATED": "لا محاكاة بعد: لم يُنشأ سجل إثبات المصدر لهذه الرسالة؛ الاستخراج محفوظ ويمكن إعادة الإرسال.",
            "MATERIALIZATION_BLOCKED:AI_READING_MISSING": "لا محاكاة بعد: لا توجد قراءة ذكاء اصطناعي محفوظة لهذه الرسالة؛ الاستخراج محفوظ.",
            "MATERIALIZATION_BLOCKED:SINGLE_TRUTH_REVIEW_REQUIRED": "لا محاكاة بعد: القراءة الموحدة تحتاج مراجعة قبل المحاكاة؛ القيم المقروءة أعلاه محفوظة.",
            "MATERIALIZATION_BLOCKED:SEMANTIC_REVIEW_REQUIRED": "لا محاكاة بعد: القراءة لم تجتز فحص مطابقة القيم للنص (حقل ناقص أو متعارض في القراءة)؛ القيم المقروءة أعلاه محفوظة وتحتاج مراجعة أو إعادة إرسال.",
            "MATERIALIZATION_BLOCKED:DRAFT_NOT_ACCEPTED": "لا محاكاة بعد: مسودة هذه الرسالة غير معتمدة بعد؛ الاستخراج محفوظ ويحتاج مراجعة.",
            "MATERIALIZATION_BLOCKED:PROVENANCE_INCOMPLETE": "لا محاكاة بعد: إثبات مصدر هذه الرسالة غير مكتمل؛ الاستخراج محفوظ.",
            "PREVIOUS_RECEIPT_NOT_MATERIALIZED": "لا محاكاة بعد: السجل السابق لهذه الرسالة لم يتحول إلى توصية قابلة للمحاكاة؛ الاستخراج محفوظ.",
        }.get(_reason)
        if _named:
            return _named
        if _reason.startswith("MATERIALIZATION_BLOCKED:CORRECTION_INCONSISTENT:"):
            _detail = _reason.split(":", 2)[2].strip()
            return f"لا محاكاة بعد: قيم التصحيح الموثق غير متسقة: {_detail} الاستخراج محفوظ ويحتاج مراجعة."
        if _reason.startswith("MATERIALIZATION_BLOCKED:CANDIDATE_CONFLICT"):
            return "لا محاكاة بعد: قيم متعارضة في القراءة؛ الاستخراج محفوظ ويحتاج مراجعة."
        return "لا محاكاة بعد: تعذّر تأكيد مطابقة القيم المقروءة للنص؛ الاستخراج محفوظ ويحتاج مراجعة."
    reason = str(replay.get("failure_reason") or "")
    termination = str(replay.get("termination_reason") or "")
    if "no evidence" in reason:
        return "لا محاكاة بعد: لا توجد شموع مكتملة من المنصة للفترة المطلوبة."
    if termination == "DAY_ZERO_DATA_INCOMPLETE":
        return "بيانات يوم النشر غير مكتملة: الشموع المتاحة لا تغطي فترة ما بعد النشر كاملة؛ النتيجة غير نهائية وقد تتغير."
    if termination == "DATA_TRUNCATED_NOT_ACTIVATED":
        return "لم يُلمس سعر الدخول ضمن البيانات المتاحة، والتغطية جزئية: النتيجة قد تتغير."
    if termination == "DATA_TRUNCATED_WHILE_ACTIVE":
        return "النتيجة غير نهائية: الصفقة ما زالت مفتوحة عند آخر شمعة متاحة، أو البيانات انتهت قبل إغلاقها."
    if replay.get("coverage_status") == "UNAVAILABLE":
        return "لا تتوفر بيانات تغطي الفترة المطلوبة"
    if replay.get("coverage_status") in {"PARTIAL_WINDOW", "GAPPED"}:
        return "التغطية جزئية: النتيجة قد تتغير."
    return "لا نتيجة نهائية بعد؛ التفاصيل محفوظة مع الاستخراج."
NO_ASSET_REPLAY_LINE = "لا محاكاة: الأصل غير مؤكد"


def _replay_failure_ar(replay: dict) -> tuple[str, str] | None:
    """Arabic explanation for a failed replay, from its internal reason only.

    ``failure_reason``/``error_type`` are internal vocabulary (a ``SANITY_*``
    code, a static provider message, or an exception class name): the card
    shows the Arabic meaning of every known one and an honest generic Arabic
    line for an unknown one, never the raw code, message, or class name.
    Returns ``(kind, text)`` or ``None`` when no failure was recorded.
    """
    reason = str(replay.get("failure_reason") or "").strip()
    error_type = str(replay.get("error_type") or "").strip()
    if not reason and not error_type:
        return None
    code = reason.split(":", 1)[0].strip().upper()
    if code == "SANITY_ENTRY_IMPLAUSIBLE":
        return ("sanity", "لم تُشغَّل المحاكاة: سعر الدخول يبعد 10 أضعاف أو أكثر عن سعر السوق وقت النشر (غالباً صفر محذوف أو سلسلة أسعار أخرى)، فلا تُحاكى خطة بسعر غير معقول.")
    if code == "SANITY_TARGET_WRONG_SIDE":
        return ("sanity", "لم تُشغَّل المحاكاة: أحد الأهداف في الجهة الخاطئة من سعر الدخول (هدف شراء عند الدخول أو أسفله، أو هدف بيع عند الدخول أو أعلاه)، فلا تُحاكى خطة بهدف غير معقول.")
    if code == "INVALID_OHLCV_VALUES":
        return ("validation", "لم تُشغَّل المحاكاة: بيانات الشموع التاريخية الواصلة غير صالحة (أسعار غير موجبة أو حجم مفقود أو سالب)، فلا تُحسب نتيجة على بيانات فاسدة.")
    if code == "CANDLE_AFTER_REPLAY_END":
        return ("validation", "لم تُشغَّل المحاكاة: وصلت شمعة تاريخية بعد نهاية فترة المحاكاة، فلا تُحسب نتيجة على بيانات خارج الفترة.")
    if "no evidence" in reason.lower():
        return ("no_evidence", "لا توجد شموع مكتملة من المنصة للفترة المطلوبة، فلا تُحسب نتيجة بلا بيانات.")
    if (error_type in {"HistoricalMarketProviderError", "HistoricalProviderThrottled"}
            or str(replay.get("failure_code") or "") == "PROVIDER_UNAVAILABLE"
            or reason.startswith(("Historical candle", "Aggregate trade"))
            or "throttled by provider" in reason or "provider throttle" in reason):
        return ("provider", "تعذر جلب بيانات الشموع التاريخية من المصدر لهذا الرمز أو هذه الفترة (غير متاح أو حُجب مؤقتًا). الرسالة محفوظة؛ أعد إرسالها لاحقًا ولا تُحسب نتيجة بلا بيانات.")
    if error_type == "HistoricalSignalValidationError":
        return ("validation", "لم تُشغَّل المحاكاة: بيانات الرسالة أو فترة المحاكاة لم تجتز فحص الصلاحية، فلا تُحسب نتيجة على بيانات غير مؤكدة. الرسالة محفوظة.")
    return ("internal", "تعذر تشغيل المحاكاة (خطأ داخلي)؛ تم حفظ الاستخراج ويمكن إعادة المحاولة لاحقًا، ولا تُحسب نتيجة لم تكتمل محاكاتها.")

def _value(source: Any, key: str, default: Any = None) -> Any:
    if isinstance(source, Mapping):
        return source.get(key, default)
    return getattr(source, key, default)


_REPLAY_STATUS_AR = {
    "COMPLETED": "اكتملت",
    "COMPLETED_UNVERIFIABLE": "اكتملت (تعذر التحقق الكامل)",
    "REPLAY_PARTIAL": "جزئية",
    "PARTIAL_WINDOW": "جزئية",
    "FAILED": "تعذر إكمالها",
    "REPLAY_FAILED": "تعذر إكمالها",
    "PROVIDER_UNAVAILABLE": "بيانات السوق غير متاحة",
    "ACTIVE": "الصفقة نشطة",
    "PENDING_ORDER": "بانتظار الدخول",
    "ACTIVE_POSITION": "الصفقة نشطة",
}
_LOOKED_NOTHING_SENT_STATUSES = frozenset({"PARTIAL", "SKIPPED", "NO_ELIGIBLE"})


def _replay_status_ar(value: Any) -> str:
    key = str(value or "").upper()
    return _text(_REPLAY_STATUS_AR.get(key, value))


def _text(value: Any, default: str = "—") -> str:
    if value is None or value == "":
        return default
    return escape(str(value))


def _source_time_text(value: Any, *, aden: bool = False) -> str:
    """Render source T0 clearly while preserving the stored timestamp."""
    if value is None or value == "":
        return "—"
    try:
        from datetime import datetime, timezone

        parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if aden:
            from zoneinfo import ZoneInfo
            parsed = parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)
            local = parsed.astimezone(ZoneInfo("Asia/Aden")).strftime("%Y-%m-%d %H:%M:%S")
            return f"\u2066{escape(local)}\u2069 (توقيت عدن)"
        if parsed.tzinfo is None:
            return escape(parsed.strftime("%Y-%m-%d %H:%M:%S UTC"))
        return escape(parsed.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"))
    except (TypeError, ValueError, OverflowError):
        return _text(value)


def _normalize_actions(actions: Sequence[str] | None) -> tuple[str, ...]:
    if not actions:
        return ()
    normalized: list[str] = []
    for action in actions:
        value = str(action).strip().upper()
        if value in _ACTION_LABELS and value not in normalized:
            normalized.append(value)
    return tuple(normalized)


def _state_for(
    *,
    visual_state: VisualCardState | str | None,
    internal_status: str | None,
    substatus: str | None,
) -> VisualCardState:
    if visual_state is not None:
        if isinstance(visual_state, VisualCardState):
            return visual_state
        try:
            return VisualCardState(str(visual_state).upper())
        except ValueError as _exc:
            _log_swallowed(log, "presentation_adapter:138", _exc, level=logging.DEBUG)
    status = " ".join(str(item or "") for item in (internal_status, substatus)).upper()
    if any(token in status for token in ("INCOMPLETE", "PARTIAL", "CONFLICT", "REVIEW_REQUIRED")):
        return VisualCardState.INCOMPLETE
    if any(token in status for token in ("UNAVAILABLE", "RETRY", "QUARANTINE", "UNVERIFIED", "FAILED")):
        return VisualCardState.UNAVAILABLE
    return VisualCardState.COMPLETE


def _route_badge(route: Any) -> str:
    normalized = str(route or "").strip().upper()
    return {
        "LIVE_REVIEW": "توصية حية",
        "HISTORICAL_CANDIDATE": "توصية تاريخية",
        "TIMELINE_EVENT": "تحديث زمني",
        "CLOSED_EVENT": "حدث إغلاق",
        "QUARANTINE": "تم الاستخراج؛ التتبع ينتظر تحقق المصدر",
        "REVISION_REVIEW": "تم الاستخراج؛ يحتاج استكمالًا بسيطًا",
        "DUPLICATE": "♻️ التوصية مسجلة مسبقاً",
        "ALREADY_REGISTERED": "♻️ التوصية مسجلة مسبقاً",
    }.get(normalized, "الحالة محدثة")



def _historical_market_label(market: Any) -> str:
    return {"SPOT": "فوري \u2066Spot\u2069", "FUTURES": "العقود الآجلة \u2066Futures\u2069"}.get(
        str(market or "").upper(), "السوق غير محدد")

def _format_targets(targets: Any, *, arabic: bool = False) -> str:
    if not targets:
        return "—"
    if isinstance(targets, Mapping):
        targets = [targets]
    if isinstance(targets, (str, bytes)):
        return _text(targets)
    if not isinstance(targets, Sequence):
        return _text(targets)
    rendered: list[str] = []
    for index, target in enumerate(targets, start=1):
        label = f"الهدف {index} \u2066TP{index}\u2069" if arabic else f"TP{index}"
        if isinstance(target, Mapping):
            price = target.get("price", target.get("value", target.get("target")))
            percentage = target.get("percentage", target.get("allocation"))
            # F-60: fall back to close_percent. Withheld only when the parser
            # explicitly marked the share as not stated (pct_observed is False);
            # targets with no provenance key (forward/review card data) show the
            # allocation they carry instead of hiding it.
            if percentage is None and target.get("pct_observed") is not False and target.get("close_percent") is not None:
                try:
                    _cp = float(target.get("close_percent"))
                    if math.isfinite(_cp) and _cp > 0:
                        percentage = f"{_cp:g}"  # a share the message itself stated; zero is absence
                except (TypeError, ValueError) as _exc:
                    _log_swallowed(log, "presentation_adapter:share", _exc, level=logging.DEBUG)
            suffix = (f" (\u2066{_text(percentage)}%\u2069)" if arabic else f" ({_text(percentage)}%)") if percentage is not None else ""
            rendered.append(f"{label}: {_text(price)}{suffix}")
        else:
            rendered.append(f"{label}: {_text(target)}")
    return "\n".join(rendered) or "—"


def _split_assumed(targets: Any) -> bool:
    """True when the shares shown were filled by the system as an equal split (the post stated none)."""
    if isinstance(targets, (str, bytes)) or not isinstance(targets, Sequence):
        return False
    rows = [t for t in targets if isinstance(t, Mapping)]
    return len(rows) > 1 and all(t.get("pct_assumed") is True for t in rows)


def _split_not_stated(targets: Any) -> bool:
    """True when several targets carry no close split stated in the message (the parser marks it pct_observed False)."""
    if isinstance(targets, (str, bytes)) or not isinstance(targets, Sequence):
        return False
    rows = [t for t in targets if isinstance(t, Mapping)]
    return len(rows) > 1 and any(t.get("pct_observed") is False for t in rows)


def _has_complete_extraction(candidate: Any) -> bool:
    """Keep extraction visibility independent from deferred semantic/replay work."""
    asset = _value(candidate, "asset", _value(candidate, "symbol"))
    side = _value(candidate, "side", _value(candidate, "direction"))
    entry = _value(candidate, "entry", _value(candidate, "entry_price"))
    stop_loss = _value(candidate, "stop_loss", _value(candidate, "sl"))
    targets = _value(candidate, "targets", _value(candidate, "take_profits"))
    return all(value not in (None, "", []) for value in (asset, side, entry, stop_loss, targets))


def _button_markup(
    actions: Sequence[str],
    callback_data_factory: Callable[[str], str] | None,
) -> InlineKeyboardMarkup | None:
    if not actions:
        return None
    factory = callback_data_factory or (lambda action: action)
    buttons = [
        InlineKeyboardButton(_ACTION_LABELS[action], callback_data=factory(action))
        for action in actions
    ]
    rows: list[list[InlineKeyboardButton]] = []
    for index in range(0, len(buttons), 2):
        rows.append(buttons[index : index + 2])
    return InlineKeyboardMarkup(rows)


def build_card(
    candidate: Any,
    *,
    temporal_route: str | None = None,
    source_timestamp: Any = None,
    source_title: Any = None,
    allowed_actions: Sequence[str] | None = None,
    visual_state: VisualCardState | str | None = None,
    internal_status: str | None = None,
    substatus: str | None = None,
    provenance: Mapping[str, Any] | None = None,
    callback_data_factory: Callable[[str], str] | None = None,
) -> TelegramCardView:
    """Build one safe card from already-authorized read data.

    The function never evaluates a temporal route and never invents an action.
    The caller must provide the actions authorized by Core.
    """

    state = _state_for(
        visual_state=visual_state,
        internal_status=internal_status,
        substatus=substatus,
    )
    actions = list(_normalize_actions(allowed_actions))
    normalized_route = str(temporal_route or "").strip().upper()
    if normalized_route in {"HISTORICAL_CANDIDATE", "QUARANTINE", "UNVERIFIED_TIME"}:
        actions = [
            action
            for action in actions
            if action not in {CardAction.ACCEPT_LIVE_REVIEW.value, CardAction.RECOVER_REVIEW.value}
        ]
    provenance = provenance or {}
    conflict = bool(provenance.get("conflict")) or str(substatus or "").upper() == "CONFLICT"
    if conflict:
        state = VisualCardState.INCOMPLETE
    elif state == VisualCardState.INCOMPLETE and _has_complete_extraction(candidate):
        # A deferred semantic/replay decision must not hide fields already extracted.
        state = VisualCardState.COMPLETE

    status_title = {
        VisualCardState.COMPLETE: "تم استخراج التوصية",
        VisualCardState.INCOMPLETE: "تم الاستخراج ويحتاج استكمالًا بسيطًا",
        VisualCardState.UNAVAILABLE: "تعذر تجهيز التوصية مؤقتًا",
    }[state]
    route_label = _route_badge(temporal_route)
    asset = _value(candidate, "asset", _value(candidate, "symbol"))
    side = _value(candidate, "side", _value(candidate, "direction"))
    entry = _value(candidate, "entry", _value(candidate, "entry_price"))
    stop_loss = _value(candidate, "stop_loss", _value(candidate, "sl"))
    targets = _value(candidate, "targets", _value(candidate, "take_profits"))
    market = _value(candidate, "market")
    structure = provenance.get("structured_review") or {}
    reasons = {code for code, _ in (structure.get("issues") or [])}
    ladder = "MULTI_ENTRY" in reasons
    weighted_levels = structure.get("entry_levels") or _value(candidate, "entry_levels") or []
    weighted_line = " | ".join(
        f"<code>{_text(level.get('price'))}</code> ({_text(level.get('weight_pct'))}%)"
        for level in weighted_levels if isinstance(level, dict))
    close_frames = [str(frame).upper() for frame in structure.get("stop_close_frames") or []]
    close_predicate = structure.get("stop_close_predicate") or {}
    historical = normalized_route in {"HISTORICAL_CANDIDATE", "TIMELINE_EVENT"}  # a timeline update is a historical card, never raw internal fields
    stop_label = "وقف الخسارة \u2066Stop Loss\u2069" if historical else "وقف الخسارة"
    entry_label = "الدخول \u2066Entry\u2069" if historical else "الدخول"
    close_line = f"{stop_label}: إغلاق شمعة " + _text(" / ".join(close_frames))
    if close_predicate.get("operator") in {"above", "below"} and close_predicate.get("level"):
        close_line += " " + ("فوق" if close_predicate["operator"] == "above" else "تحت") + " " + _text(close_predicate["level"])
    missing, corrections = _review_card_fields(candidate, provenance)
    conflicting = [] if historical else review_field_labels(provenance.get("conflicting_fields"))
    market_source = _value(candidate, "market_source")
    market_text = _historical_market_label(market)
    # Reading provenance (incl. a declared local fallback) is announced only on
    # the private preview/confirm surfaces, never on this result card; it stays
    # in the record/analysis here.
    market_note = ""
    direction = {"LONG": "شراء \u2066LONG\u2069", "SHORT": "بيع \u2066SHORT\u2069"}.get(str(side or "").upper(), "اتجاه غير محدد")
    # F: an unstated/assumed market never stands in the historical main
    # identity; the caller declares it below with its correction path.
    _market_stated = bool(market) and _value(candidate, "market_source") not in {"ASSUMED", "POLICY_DEFAULT"}
    identity_lines = ([f"{direction} · {market_text}{market_note}" if _market_stated else direction] if historical else
                      [f"الاتجاه: <code>{_text(side)}</code>", f"السوق: <code>{_text(market) if market else 'غير محدد'}</code>{market_note}"])


    lines = [
        f"<b>{status_title}</b>",
        f"الحالة: {_text(route_label)}",
        f"المصدر: {_text(source_title)}",
        f"وقت النشر: {_source_time_text(source_timestamp, aden=historical)}",
        "",
        f"الأصل: <code>{_text(asset)}</code>",
        *identity_lines,
        (f"{entry_label} الموزون: {weighted_line}" if weighted_line else
         f"{entry_label}: أوامر متعددة، ليست سعرًا واحدًا" if ladder else
         f"{entry_label}: <code>{_text(entry)}</code>" if not _value(candidate, "entry_high") else
         f"{entry_label}: <code>{_text(entry)} - {_text(_value(candidate, 'entry_high'))}</code> (منطقة دخول كما كُتبت)"),
        f"الأهداف:\n<code>{_format_targets(targets, arabic=historical)}</code>",
        (close_line + "، لا وقف باللمس" if close_frames
         else f"{stop_label}: <code>{_text(stop_loss)}</code>"),
    ]
    from capitalguard.application.services.stop_close_evidence import normalize_stop_close as _nsc
    _sc = _nsc(_value(candidate, "stop_close")) or ""
    if _sc and not close_frames:
        _nature = "إغلاق يومي" if _sc == "1d" else f"إغلاق شمعة {_sc.upper()}"
        lines.append(f"وقف الخسارة كما كُتب: مشروط بـ{_nature} (لا يُفعَّل باللمس)")
    if structure.get("target_share_each") is not None:
        lines.append(f"الحصة المكتوبة لكل هدف: {_text(structure['target_share_each'])}%")
    leverage = _value(candidate, "leverage")
    if leverage:
        leverage_label = "الرافعة \u2066Leverage\u2069" if historical else "الرافعة"
        lines.append(f"{leverage_label}: <code>{_text(leverage)}</code>")
    can_edit = CardAction.EDIT.value in actions
    if missing or conflicting or (historical and corrections):
        lines.append("")
        if missing:
            lines.append("حقول ناقصة: " + "، ".join(missing))
        if historical and corrections:
            lines.append("حقول تحتاج تصحيحًا: " + _text("؛ ".join(corrections)))
        elif conflicting:
            lines.append("حقول تحتاج تصحيحًا: " + "، ".join(conflicting))
        lines.append("اختر «تعديل القيم» للمراجعة." if can_edit else "أعد إرسال القيم الصحيحة مكتوبة بوضوح.")
    elif conflict and not historical:
        lines.extend(["", "توجد قيم متعارضة. اختر «تعديل القيم» لمراجعتها." if can_edit
                      else "توجد قيم متعارضة. أعد إرسال الرسالة بالقيم الصحيحة مكتوبة بوضوح."])
    elif state == VisualCardState.INCOMPLETE:
        lines.extend(["", "اختر «تعديل القيم» لاستكمال القراءة." if can_edit
                      else "أعد إرسال الرسالة بالقيم الناقصة مكتوبة بوضوح."])
    elif state == VisualCardState.UNAVAILABLE:
        lines.extend(["", "يمكنك إعادة المحاولة أو استخدام الإدخال اليدوي إذا كان متاحًا."])

    return TelegramCardView(
        text="\n".join(lines),
        reply_markup=_button_markup(actions, callback_data_factory),
        visual_state=state,
        actions=tuple(actions),
    )


def review_field_labels(fields) -> list[str]:
    labels = {"asset": "الأصل", "direction": "الاتجاه", "side": "الاتجاه", "market": "السوق",
              "entry": "الدخول", "entry_high": "الدخول", "stop_loss": "سعر الوقف", "stop_close": "شرط إغلاق الوقف",
              "targets": "الأهداف ونسب الإغلاق", "target": "الأهداف ونسب الإغلاق", "leverage": "الرافعة", "semantic_sanity": "اتساق مستويات الخطة"}
    return list(dict.fromkeys(labels[field.split("[")[0]] for field in (fields or [])
                             if isinstance(field, str) and field.split("[")[0] in labels))



def _review_card_fields(candidate: Any, provenance: Mapping[str, Any]) -> tuple[list[str], list[str]]:
    """The displayed values own completeness; verified evidence owns corrections."""
    value_keys = {"asset": ("asset", "symbol"), "direction": ("side", "direction"), "side": ("side", "direction"),
                  "entry": ("entry", "entry_price"), "stop_loss": ("stop_loss", "sl"),
                  "targets": ("targets", "take_profits"), "target": ("targets", "take_profits")}
    missing = []
    for field in provenance.get("missing_fields") or []:
        if not isinstance(field, str):
            continue
        root = field.split("[")[0]
        if not any(_value(candidate, key) not in (None, "", [], ()) for key in value_keys.get(root, (root,))):
            missing.append(field)
    review = provenance.get("structured_review") or {}
    if (review.get("stop_close_predicate") or {}).get("level"):
        missing = [f for f in missing if f != "stop_loss"]
    details = []
    for code, _ in review.get("issues") or []:
        if code == "SHARES_NOT_CARRIED":
            total = review.get("invalid_target_share_total")
            details.append(f"مجموع الحصص المكتوبة \u2066{total}%\u2069 بدلًا من \u2066100%\u2069" if total is not None else
                           "تعذّر ربط كل حصة مكتوبة بالهدف المقابل لها في القراءة")
        elif code == "STOP_CLOSE_UNRESOLVED":
            details.append("شرط إغلاق شمعة الوقف لا يطابق الشرط المكتوب أو لم يُقرأ كاملًا")
        elif code == "MULTI_ENTRY":
            details.append("القراءة تعلن أكثر من مستوى دخول دون اكتمال مستوياته؛ لا تكفي قراءة سعر واحد")
    geometric = {
        "LONG_STOP_MUST_BE_BELOW_ENTRY": "وقف الخسارة يجب أن يكون أدنى من الدخول في توصية شراء",
        "SHORT_STOP_MUST_BE_ABOVE_ENTRY": "وقف الخسارة يجب أن يكون أعلى من الدخول في توصية بيع",
        "LONG_TARGET_MUST_BE_ABOVE_ENTRY": "أهداف الشراء يجب أن تكون أعلى من سعر الدخول",
        "SHORT_TARGET_MUST_BE_BELOW_ENTRY": "أهداف البيع يجب أن تكون أدنى من سعر الدخول",
        "LONG_TARGETS_NOT_ASCENDING": "أسعار أهداف الشراء ليست مرتّبة تصاعديًا",
        "SHORT_TARGETS_NOT_DESCENDING": "أسعار أهداف البيع ليست مرتّبة تنازليًا",
        "TARGET_CLOSE_PERCENT_INVALID": "حصة هدف خارج المجال من صفر إلى 100%",
        "TARGET_CLOSE_PERCENT_OVER_100": "مجموع حصص الأهداف يتجاوز 100%",
        "MARKET_CONFLICT": "السوق المقروء لا يطابق التصريح الواضح في النص أو أن النص يذكر سوقين",
        "MARKET_NOT_CARRIED": "النص يصرّح بالسوق، لكن القراءة لم تنقل السوق المذكور",
        "SOURCE_CHANGED": "النص الحالي ليس النص الذي قرأه القارئ",
    }
    details.extend(geometric[code] for code, _ in review.get("issues") or []
                   if code in geometric and not (code == "TARGET_CLOSE_PERCENT_OVER_100" and review.get("invalid_target_share_total")))
    if (provenance.get("market_resolution") or {}).get("source") == "CONFLICT" and not any(
            code == "MARKET_CONFLICT" for code, _ in review.get("issues") or []):
        details.append("المصدر يذكر سوقين مختلفين")
    for field in provenance.get("conflicting_fields") or []:
        if not isinstance(field, str):
            continue
        rows = (provenance.get("field_evidence") or {}).get(field) or []
        values = {str(row.get("normalized_value")) for row in rows if row.get("normalized_value") is not None}
        labels = review_field_labels([field])
        if field != "targets" and labels and len(values) > 1:
            details.append(f"{labels[0]}: ظهرت له قيم مختلفة في المصدر")
        elif labels and not any(issue_field == field or {str(issue_field), field} <= {"target", "targets"}
                                 for _, issue_field in review.get("issues") or []):
            details.append(f"{labels[0]}: تعذّر توثيق التعارض من القيم المتاحة")
    return review_field_labels(missing), list(dict.fromkeys(details))


def structured_review_card_lines(structure: dict, *, include_terms=True) -> list[str]:
    lines = []
    legs = structure.get("entry_legs") or []
    if legs:
        parts = [f"دخول {leg['n']}: السعر {leg['price']}" + (f"، الوزن {leg['weight_pct']}%" if leg.get("weight_pct") else "")
                 + ("، وسم CMP" if leg.get("cmp") else "") for leg in legs]
        lines.append("أوامر الدخول المكتوبة: " + " | ".join(parts))
    if include_terms and structure.get("target_share_each") is not None:
        lines.append(f"الحصة المكتوبة لكل هدف: {structure['target_share_each']}%")
    if include_terms and structure.get("source_leverage"):
        from .leverage_text import format_leverage_label
        lines.append(f"الرافعة \u2066Leverage\u2069 المكتوبة في النص (للمراجعة): "
                     f"{format_leverage_label(structure['source_leverage'])}")
    frames = structure.get("stop_close_frames") or []
    if include_terms and frames:
        condition = "شرط الوقف المكتوب: إغلاق شمعة " + " / ".join(str(tf).upper() for tf in frames)
        predicate = structure.get("stop_close_predicate") or {}
        operator = {"below": "دون", "above": "فوق"}.get(predicate.get("operator"))
        if operator and predicate.get("level"):
            condition += f" {operator} {predicate['level']}"
        lines.append(condition)
    return lines


def closed_result_lines(closed_result: Mapping[str, Any] | None) -> list[str]:
    """Label for a message that reports an already finished trade. It is recorded and simulated, never rejected."""
    if not closed_result:
        return []
    out = ["🔒 تبدو هذه الرسالة نتيجة صفقة مغلقة منشورة. لا تُرفض، وحالة المحاكاة موضحة أدناه."]
    pct = closed_result.get("stated_result_pct")
    if pct not in (None, ""):
        out.append(f"النتيجة المعلنة في المصدر: <code>{_text(pct)}%</code> (للمقارنة مع نتيجة المحاكاة).")
    out.append("⏱ إن حوكيت، تبدأ المحاكاة من وقت نشر الرسالة في المصدر، لا من دخول الصفقة؛ وقت الإشارة الأصلي غير معروف، فقد تختلف النتيجة.")
    return out


def _coverage_notice_lines(replay: Mapping[str, Any], status: str) -> list[str]:
    """Use only existing coverage evidence; no new outcome or actions are inferred."""
    copy = REPLAY_COVERAGE
    raw_ratio = replay.get("coverage_ratio")
    ratio_text = copy["unknownRatio"]
    if raw_ratio is not None and not isinstance(raw_ratio, bool):
        try:
            fraction = float(raw_ratio)
        except (ValueError, TypeError, OverflowError) as exc:
            _log_swallowed(log, "presentation_adapter:replay_coverage_ratio", exc, level=logging.DEBUG)
        else:
            if 0 <= fraction <= 1:
                ratio_text = f"<code>{fraction * 100:.2f}%</code>"
    coverage_status = replay.get("coverage_status") or ("PARTIAL_WINDOW" if status == "PARTIAL_WINDOW" else None)
    lines = [
        f"⚠️ <b>{copy['heading']}</b>",
        copy["consequence"],
        f"{copy['statusLabel']}: {replay_coverage_label(coverage_status)}",
        f"{copy['ratioLabel']}: {ratio_text}",
    ]
    if replay.get("coverage_start"):
        lines.append(f"{copy['fromLabel']}: <code>{_text(replay['coverage_start'])}</code>")
    if replay.get("coverage_end"):
        lines.append(f"{copy['throughLabel']}: <code>{_text(replay['coverage_end'])}</code>")
    return [*lines, copy["noRetryExplain"]]


def build_single_result_card(
    candidate: Any,
    *,
    temporal_route: str | None = None,
    source_timestamp: Any = None,
    source_title: Any = None,
    allowed_actions: Sequence[str] | None = None,
    visual_state: VisualCardState | str | None = None,
    internal_status: str | None = None,
    substatus: str | None = None,
    provenance: Mapping[str, Any] | None = None,
    financial_outcome: Mapping[str, Any] | None = None,
    replay_result: Mapping[str, Any] | None = None,
    callback_data_factory: Callable[[str], str] | None = None,
    possible_duplicate_of: Any = None,
    needs_review: bool = False,
    review_reasons: tuple = (),
    entry_note: Any = None,
    closed_result: Mapping[str, Any] | None = None,
    value_warnings: tuple = (),
) -> TelegramCardView:
    """Build a single-forward card: clean decision and result values only."""

    # The market the result was measured on is a value the trader needs,
    # shown short with no explanation of how it was chosen.
    _replay0 = replay_result or {}
    # The actual measured series, from whichever path decided it: replay
    # assumption/fallback, or the candidate's own assumed/policy market.
    # Header, retained identity and detail must all name this one market.
    _assumed_market = None
    if _replay0.get("market_fallback") or not _value(candidate, "market") or \
            _value(candidate, "market_source") in {"ASSUMED", "POLICY_DEFAULT"}:
        _assumed_market = _replay0.get("assumed_market")
    if not _assumed_market and _value(candidate, "market_source") in {"ASSUMED", "POLICY_DEFAULT"}:
        _assumed_market = _value(candidate, "market")
    if _assumed_market and str(_assumed_market).upper() not in {"SPOT", "FUTURES"}:
        _assumed_market = None
    # Shares carried on every displayed target and a zone result computed
    # from the stated split retire the reading-time SHARES_NOT_CARRIED
    # warning: the card must not warn that shares could not be linked
    # while showing those shares and their result (2026-12-31 report).
    # Retirement is gated on the source-vs-reading evidence, never on the
    # reading's own shares alone: a reading of 50/50 against source
    # evidence of 40/60 is a real conflict (share_source CONFLICTING in
    # the review's data contract) and the warning must stand. Without
    # that evidence in provenance there is nothing to check against, so
    # the warning stands too.
    _zones0 = _replay0.get("zones") if isinstance(_replay0.get("zones"), Mapping) else {}
    if (_zones0.get("mode") == "EDGE_ORDER" and _zones0.get("status") == "OK"
            and _zones0.get("split_stated") is not False
            and _zones0.get("shares_money_blocked") is not True and provenance):
        _tgts0 = _value(candidate, "targets") or []
        _shares0 = []
        for _t0 in _tgts0 if isinstance(_tgts0, Sequence) else []:
            _s0 = (_t0.get("close_percent", _t0.get("percentage", _t0.get("allocation")))
                   if isinstance(_t0, Mapping) else None)
            try:
                _shares0.append(float(_s0))
            except (TypeError, ValueError):
                _shares0.append(0.0)
        _review0 = provenance.get("structured_review") or {}
        _contract0 = ((_review0.get("data_contract") or {}).get("shares")
                      if isinstance(_review0, Mapping) else None)
        _source_ok = False
        if isinstance(_contract0, Mapping) and not _review0.get("share_evidence_unread") \
                and _review0.get("invalid_target_share_total") is None \
                and not {str(f).split("[")[0] for f in provenance.get("conflicting_fields") or []} \
                & {"target", "targets"}:
            _rows0 = _contract0.get("targets") or []
            try:
                _contract_shares = [float(r.get("share_pct")) for r in _rows0
                                    if isinstance(r, Mapping)]
            except (TypeError, ValueError):
                _contract_shares = []
            _source_ok = (
                str(_contract0.get("status") or "").upper()
                in {"COMPLETE", "PARTIAL_DECLARED", "SINGLE_TARGET"}
                and _contract0.get("money_blocked") is False
                and len(_contract_shares) == len(_shares0)
                and all(abs(a - b) < 1e-9
                        for a, b in zip(_contract_shares, _shares0))
                and all(str(r.get("share_source") or "").upper()
                        in {"STATED", "USER_CORRECTED"}
                        for r in _rows0 if isinstance(r, Mapping)))
        _zone_shares = _zones0.get("target_shares_pct")
        if _source_ok and isinstance(_zone_shares, Sequence) and _zone_shares:
            try:
                _source_ok = len(_zone_shares) == len(_shares0) and all(
                    abs(float(a) - b) < 1e-9 for a, b in zip(_zone_shares, _shares0))
            except (TypeError, ValueError):
                _source_ok = False
        if _source_ok and _shares0 and all(0 < s <= 100 for s in _shares0) \
                and sum(_shares0) <= 100.01:
            _prov = dict(provenance)
            _review = dict(_prov.get("structured_review") or {})
            _review["issues"] = [(c, f) for c, f in (_review.get("issues") or [])
                                 if c != "SHARES_NOT_CARRIED"]
            _prov["structured_review"] = _review
            provenance = _prov
    base = build_card(
        candidate,
        temporal_route=temporal_route,
        source_timestamp=source_timestamp,
        source_title=source_title,
        allowed_actions=allowed_actions,
        visual_state=visual_state,
        internal_status=internal_status,
        substatus=substatus,
        provenance=provenance,
        callback_data_factory=callback_data_factory,
    )
    historical = str(temporal_route or "").strip().upper() in {"HISTORICAL_CANDIDATE", "TIMELINE_EVENT"}
    replay = replay_result or {}
    if historical:
        # F: qualified result first; the extraction/work-statement head and
        # its internal sections never stand on the historical face.  The
        # base card keeps the plan values (entry, numbered targets, stop).
        from .historical_face import market_correction_line, qualified_title, source_line
        _base_lines = base.text.split("\n")
        _drop = ("<b>تم استخراج", "<b>تم الاستخراج", "<b>تعذر تجهيز", "الحالة:", "المصدر:", "وقت النشر:")
        _kept = [ln for ln in _base_lines if not ln.startswith(_drop)]
        if _assumed_market:
            # Retained base identity must not contradict the correction
            # line (e.g. Futures in identity, measured on Spot fallback).
            for _lbl in ("فوري \u2066Spot\u2069", "العقود الآجلة \u2066Futures\u2069"):
                _kept = [ln.replace(f" · {_lbl}", "") for ln in _kept]
        _stated_market = _value(candidate, "market") if (
            _value(candidate, "market") and not _assumed_market
            and _value(candidate, "market_source") not in {"ASSUMED", "POLICY_DEFAULT"}) else None
        _market_label = {"SPOT": "Spot", "FUTURES": "Futures"}.get(str(_stated_market or "").upper())
        lines = [qualified_title(candidate if isinstance(candidate, Mapping) else {},
                                 replay, market_label=_market_label),
                 source_line(source_title, source_timestamp), ""]
        lines.extend(_kept)
        if _assumed_market or not _value(candidate, "market"):
            _declared = _value(candidate, "market") if _value(
                candidate, "market_source") not in {"ASSUMED", "POLICY_DEFAULT"} else None
            lines.append(market_correction_line(
                _assumed_market or replay.get("assumed_market"), stated_market=_declared))
    else:
        lines = [base.text]
    duplicate = bool(replay.get("duplicate")) or str(replay.get("status") or "").upper() == "ALREADY_REGISTERED" or bool(_value(candidate, "_duplicate_resolution"))
    if duplicate:
        lines.append("♻️ سبق تسجيل هذه الرسالة من المصدر نفسه. لم تُنشأ توصية جديدة؛ النتيجة أدناه تخص السجل السابق.")
        if replay.get("reprocess_lineage"):
            lines.append("أُعيدت معالجة الحصص من قراءة الاستقبال الجديد لأن قراءة السجل السابق كانت ناقصة الحصص؛ السجل الأصلي لم يُحذف والمكررة خارج مقام القياس.")
    elif replay.get("record_reuse") == "PRE_EXISTING_MATERIALIZATION_PLAN_MISMATCH":
        lines.append("⚠️ القياس أدناه نتيجة خطة سابقة مختلفة (أوزان دخول أو شرط وقف مختلف عن القراءة الحالية)؛ لم تُحاكَ القراءة الحالية بهذه الخطة، والسجل الأصلي لم يُعدَّل والمكررة خارج مقام القياس.")
    elif replay.get("record_reuse"):
        lines.append("⚠️ القياس أدناه من سجل سابق لهذه الرسالة، لا من محاكاة جديدة للقراءة الحالية؛ السجل الأصلي لم يُعدَّل والمكررة خارج مقام القياس.")
    elif replay.get("reprocess_lineage"):
        lines.append("أُعيدت معالجة الحصص من قراءة الاستقبال الجديد لأن قراءة السجل السابق كانت ناقصة الحصص؛ السجل الأصلي لم يُحذف والمكررة خارج مقام القياس.")
    review_blocked = (str(replay.get("status") or "").upper() == "REVIEW_REQUIRED" or
                      str(replay.get("materialization_status") or "").upper() == "BLOCKED")
    if needs_review and not review_blocked:
        if review_reasons:
            lines.append("⚠️ تحتاج مراجعة:")
            lines.extend(f"• {_text(r)}" for r in review_reasons[:6])
        else:
            lines.append("⚠️ تحتاج مراجعة: القيم قُرئت آلياً من الرسالة ولم تُراجَع بعد مقابل نصها.")
        if replay.get("measurement") or str(replay.get("replay_status") or "").upper() in {"COMPLETED", "COMPLETED_UNVERIFIABLE", "PARTIAL", "PARTIAL_WINDOW"}:
            lines.append("🧪 نتيجة المحاكاة أدناه مؤقتة حتى تُراجَع القراءة.")
    if _value(candidate, "market_leverage_conflict"):
        lines.append("⚠️ تحتاج مراجعة: السوق المذكور في الرسالة فوري مع ذكر رافعة؛ المحاكاة تستخدم السوق المذكور (" + ("الفوري" if str(_value(candidate, "market") or "").upper() == "SPOT" else _text(_value(candidate, "market") or "—")) + ")")
    lines.extend(closed_result_lines(closed_result))
    lines.extend(f"⚠️ {_text(w)}" for w in value_warnings[:3])
    if possible_duplicate_of:
        lines.append(f"⚠️ قد تكون مكررة لصفقة سابقة ({_text(possible_duplicate_of)})")
    lines.extend(["", "<b>النتيجة</b>"])
    replay = replay_result or {}
    if replay.get("zones"):
        from .zones_card import zones_lines
        lines.extend(zones_lines(replay.get("zones")))
    outcome = dict(financial_outcome or {})
    if outcome.get("exit_price") is None:
        outcome["exit_price"] = _value(candidate, "exit_price")
    replay_status = str(replay.get("replay_status") or "").upper()
    _failure_reason_shown = False
    assumed_series = str(_assumed_market or replay.get("assumed_market")
                         or _value(candidate, "market") or "FUTURES").upper()
    series = (_historical_market_label(assumed_series) if historical else
              "السوق الفوري" if assumed_series == "SPOT" else "العقود الآجلة")
    _ez = replay.get("zones")
    if isinstance(_ez, dict) and _ez.get("mode") == "EDGE_ORDER" and _ez.get("status") == "OK":
        # D27: the whole result comes from the zone order at its touched edge. The entry-price replay below it would
        # show another entry, events and P/L for the same post, so it is not shown.
        pass
    elif replay.get("measurement"):
        from .measurement_card import measurement_card
        meas = replay["measurement"]
        _z = replay.get("zones")
        if isinstance(_z, dict) and _z.get("status") == "OK" and _z.get("weights") != "STATED":
            meas = dict(meas); meas["pnl_undecided"] = True   # never an aggregate P/L that contradicts "undecided" (#24)
        parts = []
        if replay.get("interval"):
            parts.append(f"الفاصل {replay['interval']}")
        if meas.get("candles_used"):
            parts.append(f"{int(meas['candles_used'])} شمعة")
        _cov = replay.get("coverage_ratio")
        if isinstance(_cov, (int, float)) and not isinstance(_cov, bool):
            parts.append(f"تغطية {float(_cov) * 100:.0f}%")
        from ...application.services.replay_measurement import claim_comparison, claim_from_stated, claim_verdict
        # Data caveats the old branch used to show: partial coverage, activation/entry risk, unverifiable order, truncation.
        _caveats = []
        if isinstance(_cov, (int, float)) and not isinstance(_cov, bool) and float(_cov) < 0.999 or str(replay.get("coverage_status") or "").upper() in {"PARTIAL_WINDOW", "GAPPED", "UNAVAILABLE"}:
            _caveats.append("PARTIAL_COVERAGE")
        if replay_status == "COMPLETED_UNVERIFIABLE":
            _caveats.append("UNVERIFIABLE_ORDER")
        if replay.get("activation_risk") or replay.get("entry_ambiguity"):
            _caveats.append("ACTIVATION_RISK")
        _term = str(replay.get("termination_reason") or "")
        if _term == "STOP_BEFORE_ENTRY":
            meas = dict(meas); meas["status"] = "STOP_BEFORE_ENTRY"
        if _term == "DAY_ZERO_DATA_INCOMPLETE":
            _caveats.append("DAY_ZERO_INCOMPLETE")
        if _term == "DATA_TRUNCATED_NOT_ACTIVATED":
            _caveats.append("TRUNCATED_NOT_ACTIVATED")
        elif _term == "DATA_TRUNCATED_WHILE_ACTIVE":
            _caveats.append("TRUNCATED_WHILE_ACTIVE")
        # A verdict line only exists when the source stated a result (stored closed-result label). No stated result: no line.
        _claim = claim_from_stated(closed_result, _value(candidate, "stop_loss"))
        # PR B: per-target stated shares reach the card so each target line shows its share.
        _tgts = _value(candidate, "targets") or []
        # Stage 6: one share source for calculation and display; partial or
        # absent shares travel as written (None), never dropped wholesale.
        _shares = [t.get("close_percent", t.get("percentage")) if isinstance(t, dict) else None
                   for t in _tgts] if _tgts else None
        lines.append(measurement_card(meas, data_line=None,
                                      verdict=claim_verdict(_claim, meas, tuple(_caveats)) if _claim is not None else None,
                                      claim_comparison=claim_comparison(_claim, meas, tuple(_caveats)) if _claim is not None else None,
                                      caveats=tuple(_caveats), stated_pct=(_claim or {}).get("stated_pct"),
                                      leverage=_value(candidate, "leverage"), shares=_shares,
                                      stop_condition=_value(candidate, "stop_close"),
                                      market_price=replay.get("market_price") if isinstance(replay, dict) else None))
    elif replay.get("measurement_unavailable") and replay_status not in {"COMPLETED", "COMPLETED_UNVERIFIABLE"}:
        from .measurement_card import unavailable_card
        lines.append(unavailable_card("", str(replay["measurement_unavailable"])).lstrip("\n"))
        _failure = _replay_failure_ar(replay) if replay.get("failure_reason") else None
        if _failure:
            # The unavailable card already states a provider/no-candle cause in
            # Arabic; a second identical line adds nothing. Any other cause is
            # named once, in Arabic, never as its raw internal code/message.
            _already_stated = (
                (str(replay["measurement_unavailable"]) == "PROVIDER_ERROR" and _failure[0] == "provider")
                or (str(replay["measurement_unavailable"]) == "NO_COMPLETED_CANDLE" and _failure[0] == "no_evidence")
            )
            if not _already_stated:
                lines.append(f"السبب: {_failure[1]}")
            _failure_reason_shown = True
    elif replay_status in {"COMPLETED", "COMPLETED_UNVERIFIABLE", "ACTIVE", "PENDING_ORDER", "ACTIVE_POSITION"}:
        if replay_status in {"ACTIVE", "PENDING_ORDER"} and not replay.get("lifecycle_status"):
            replay = dict(replay)
            replay["lifecycle_status"] = "ACTIVE_POSITION" if replay_status == "ACTIVE" else "PENDING_ORDER"
        lines.extend(format_financial_replay_result(replay))
        _start_line = _simulation_start_line(replay)
        if _start_line:
            lines.append(_start_line)
    elif replay:
        replay_message = {
            "ALREADY_REGISTERED": "هذه الرسالة مسجلة مسبقًا؛ لم تُنشأ توصية جديدة.",
            "BLOCKED": "المحاكاة التاريخية مؤجلة؛ نتيجة الاستخراج جاهزة.",
            "REVIEW_REQUIRED": "المحاكاة التاريخية تنتظر استكمال القيم؛ يمكنك تعديل الاستخراج.",
            "REPLAY_PENDING": "المحاكاة التاريخية قيد الانتظار؛ تم حفظ الاستخراج.",
            "FAILED": "تعذر تشغيل المحاكاة التاريخية الآن؛ تم حفظ الاستخراج.",
            "REPLAY_FAILED": "تعذر إكمال المحاكاة التاريخية؛ تم حفظ الاستخراج.",
            "PROGRESSION_FAILED": "تعذر تجهيز المحاكاة التاريخية؛ تم حفظ الاستخراج.",
            "PROVIDER_UNAVAILABLE": "تعذر جلب بيانات السوق الآن؛ تم حفظ الاستخراج ويمكن إعادة المحاولة لاحقًا.",
            "PARTIAL_WINDOW": "حُفظت القيم المقروءة من الرسالة.",
            "PARTIAL": "المحاكاة التاريخية جزئية؛ تم حفظ ما توفر.",
            "NOT_MATERIALIZED": "لم تُنشأ إشارة لهذه الرسالة بعد؛ تم حفظ الاستخراج.",
        }.get(replay_status, "المحاكاة التاريخية لم تكتمل بعد؛ تم حفظ الاستخراج.")
        if review_blocked:
            missing, corrections = _review_card_fields(candidate, provenance or {})
            if historical and (missing or corrections):
                replay_message = ("لا محاكاة بعد: استكمل الحقول الناقصة أعلاه." if missing else
                                  "لا محاكاة بعد: راجع سبب التصحيح أعلاه.")
            else:
                replay_message = _partial_reason_line(replay)
        elif replay_status in {"REPLAY_PARTIAL", ""} or replay_status not in _KNOWN_REPLAY_STATUSES:
            replay_message = _partial_reason_line(replay)
        if not _value(candidate, "asset") and replay_status != "ALREADY_REGISTERED":
            # No signal can exist without a confirmed asset, so no replay was ever possible: say that, not "failed".
            replay_message = NO_ASSET_REPLAY_LINE
        lines.append(replay_message)
        if not _value(candidate, "asset") and replay_status == "ALREADY_REGISTERED":
            lines.append(NO_ASSET_REPLAY_LINE)
        if not review_blocked and replay.get("failure_reason") and replay_status in {"FAILED", "REPLAY_FAILED", "PROVIDER_UNAVAILABLE"} and _value(candidate, "asset"):
            _failure = _replay_failure_ar(replay)
            if _failure:
                lines.append(f"السبب: {_failure[1]}")
                _failure_reason_shown = True
        if replay_status in {"PARTIAL_WINDOW", "REPLAY_PARTIAL"} and _value(candidate, "asset"):
            lines.extend(_coverage_notice_lines(replay, replay_status))
    elif outcome.get("status") or outcome.get("reported_pnl_pct") is not None or outcome.get("derived_pnl_pct") is not None:
        lines.append("ادّعى المصدر نتيجة مغلقة، ولم تُعتبر محاكاة موثقة بعد:")
        if outcome.get("status") is not None:
            lines.append(f"الحالة: {status_label_ar(outcome.get('status'))}")
        if outcome.get("reported_pnl_pct") is not None:
            lines.append(f"النتيجة المذكورة: <code>{_text(outcome.get('reported_pnl_pct'))}%</code>")
        if outcome.get("derived_pnl_pct") is not None:
            lines.append(f"النتيجة المحسوبة من الدخول والخروج: <code>{_text(outcome.get('derived_pnl_pct'))}%</code>")
        if outcome.get("exit_price") is not None:
            lines.append(f"سعر الخروج: <code>{_text(outcome.get('exit_price'))}</code>")
        lines.append("القياس عندنا يحتاج دليلاً ومحاكاة مستقلين قبل الحكم على الادعاء.")
    else:
        lines.append("المحاكاة التاريخية: لم تُنفذ بعد")
        lines.append("حُفظت القراءة، وتحتاج النتيجة إلى بيانات السوق والمحاكاة قبل اعتبارها محققة.")
    if replay_status in {"FAILED", "REPLAY_FAILED"} and replay.get("error_type") and not _failure_reason_shown:
        # One Arabic explanation, once: a provider failure, a sanity refusal,
        # and a code error are different causes and are not reported as one
        # another; the exception class name itself never reaches the card.
        _failure = _replay_failure_ar(replay)
        if _failure:
            lines.append(f"⚠️ {_failure[1]}")
    elif _value(candidate, "market_source") == "INFERRED_LEVERAGE" and (
        replay_status == "PROVIDER_UNAVAILABLE" or replay.get("failure_code") == "PROVIDER_UNAVAILABLE"
    ):
        lines.append("⚠️ بيانات العقود غير متاحة")
    # F: no orphan cancel button on a completed result; Arabic action
    # buttons only where an action still exists.  Defined terms only.
    _meas = replay.get("measurement") if isinstance(replay.get("measurement"), Mapping) else {}
    _lifecycle = str(_meas.get("status") or replay.get("lifecycle_status") or "").upper()
    _completed = _lifecycle.startswith("CLOSED") or _lifecycle in {"NOT_ENTERED", "STOP_BEFORE_ENTRY"}
    _actions = tuple(a for a in base.actions if not (_completed and a == CardAction.DISMISS.value))
    from .historical_face import defined_terms
    return TelegramCardView(
        text=defined_terms("\n".join(lines)) if historical else "\n".join(lines),
        reply_markup=_button_markup(_actions, callback_data_factory) if _actions != base.actions else base.reply_markup,
        visual_state=base.visual_state,
        actions=_actions,
    )


_C_BUCKET_AR = {
    "duplicate": "مكررة (سبق تسجيلها)",
    "extraction_failed": "فشل الاستخراج",
    "incomplete": "تحتاج استكمالًا",
    "closed_targets": "أُغلقت بالأهداف",
    "closed_stop": "أُغلقت بالوقف",
    "closed_manual": "إغلاق يدوي/آخر",
    "administratively_closed": "إغلاق إداري بلا نتيجة سوق، مستبعد من مقام الفوز والخسارة وR",
    "expired_before_entry": "انتهت قبل الدخول",
    "pending": "تنتظر نتيجة",
    "active": "نشطة",
    "cancelled": "ملغاة",
    "measurement_failed": "تعذر قياسها",
    "other_unclassified": "غير مصنفة",
    "target_study": "دراسة أهداف",
    "unavailable": "غير متاحة",
    "closed_without_measurement": "مغلقة بلا قياس مكتمل",
}

def _c_reason_ar(code) -> str:
    """Arabic display name for a not-measurable reason code, from the one
    presenter; an unknown code is named unavailable, never echoed raw."""
    return reason_label_ar(code)

_C_BASIS_AR = {
    "MEASURED": "قياس من أحداث السوق المخزنة",
    "WEIGHTED_EXITS": "مخارج موزونة الحجم",
    "LEGACY_LAST_EXIT": "سجل قديم بآخر خروج",
    "DECLARED": "معلن في المصدر",
    "UNKNOWN": "أساس غير معروف",
}


def _c_basis_mix_ar(basis_mix: Mapping[str, Any]) -> str:
    return " · ".join(
        f"{_C_BASIS_AR.get(str(k), 'أساس غير متاح')} {_text(v)}" for k, v in sorted(basis_mix.items()) if v
    )


def _c_contract_lines(contract: Mapping[str, Any]) -> list[str]:
    """Render the C summary contract with every denominator declared. Values come only from the
    Core contract; this adds no arithmetic of its own."""
    inputs = contract.get("inputs") or {}
    outcome = contract.get("outcome") or {}
    eligibility = contract.get("eligibility") or {}
    r_block = contract.get("r_multiple") or {}
    breakdown = inputs.get("breakdown") or {}
    measurable = outcome.get("measurable") or {}
    target_hits = outcome.get("target_hits") or {}
    not_measurable = outcome.get("not_measurable") or {}

    if contract.get("unavailable"):
        return ["", "<b>نتيجة الدفعة ومصير مدخلاتها:</b>",
                "⚠️ سجل نتيجة الدفعة غير متاح حاليًا؛ لا يُعرض مقام أو نسبة من دون تحقق."]

    lines = ["", "<b>نتيجة الدفعة ومصير مدخلاتها:</b>"]
    if not inputs.get("received"):
        lines.append("لا عينة: لم تُستلم عناصر في هذه الدفعة، فلا نتيجة ولا مقام.")
        lines.append("لا تُعرض نسبة فوز: لا نتائج مغلقة مقاسة.")
        return lines
    lines.append(f"المدخلات المستلمة: {_text(inputs.get('received'))}")
    bucket_parts = [
        f"{_C_BUCKET_AR.get(key, 'خانة غير متاحة')} {_text(value)}"
        for key, value in breakdown.items() if value
    ]
    if bucket_parts:
        lines.append(" · ".join(bucket_parts))
    if inputs.get("reconciled"):
        lines.append(f"مجموع الخانات: {_text(inputs.get('accounted'))} من {_text(inputs.get('received'))} مستلمة")
    else:
        lines.append(f"⚠️ مدخلات لم تُحسم في التصنيف: {_text(inputs.get('unaccounted'))}")
    denominator = outcome.get("denominator")
    if denominator is not None:
        # Declared denominator honesty: a zero denominator with named
        # exclusions is information, not a zero-as-result (empty batch
        # above is the no-sample case).
        lines.append(f"مقام معدل الفوز: {_text(denominator.get('count'))} نتيجة مغلقة مقاسة (مستقل عن عدد المستلمة)")
        excluded = denominator.get("excluded") or {}
        exclusion_labels = {"duplicate": "مكررة سبق تسجيلها", "extraction_failed": "تعذر استخراجها",
                            "incomplete": "دون نتيجة مكتملة", "active": "نشطة ولم تُغلق"}
        terms = " · ".join(f"{exclusion_labels.get(key, _C_BUCKET_AR.get(key, 'خانة غير متاحة'))} {_text(value)}" for key, value in excluded.items() if value)
        if terms:
            lines.append(f"خارج مقام القياس: {terms}")
    closed_records = measurable.get("closed_records") or 0
    _wl = " · ".join(f"{label} {_text(measurable.get(key))}" for key, label in
                      (("win", "رابحة"), ("loss", "خاسرة"), ("breakeven", "متعادلة")) if measurable.get(key))
    if closed_records or measurable.get("count"):
        lines.append(f"مغلقة مقاسة: {_text(measurable.get('count'))} من {_text(closed_records)} مغلقة"
                     + (f" ({_wl})" if _wl else ""))
    else:
        lines.append("لا نتائج مغلقة مقاسة في هذه الدفعة بعد.")
    if measurable.get("basis_mix"):
        lines.append(f"أساس المقاسة: {_c_basis_mix_ar(measurable['basis_mix'])}")
    if inputs.get("reconciled") and eligibility.get("ratios_shown") and measurable.get("count") and measurable.get("win_rate_pct") is not None:
        lines.append(
            f"نسبة الفوز: {_text(measurable.get('win_rate_pct'))}% من {_text(measurable.get('count'))} مغلقة مقاسة"
        )
    elif not inputs.get("reconciled"):
        lines.append("لا تُعرض نسبة فوز: لم يتطابق تصنيف المدخلات مع عدد المستلمة.")
    elif not measurable.get("count"):
        lines.append("لا تُعرض نسبة فوز: لا نتائج مغلقة مقاسة.")
    elif measurable["count"] < (eligibility.get("min_sample") or 1):
        lines.append(
            f"لا تُعرض نسبة فوز: المقاسة {_text(measurable.get('count'))} دون الحد المعتمد {_text(eligibility.get('min_sample'))}"
        )
    else:
        lines.append("لا تُعرض نسبة فوز: النسبة غير متاحة من العقد.")
    if not_measurable:
        # Reason codes are internal vocabulary: the user sees the Arabic name, never the code.
        reasons = " · ".join(f"{_c_reason_ar(k)}: {_text(v)}" for k, v in sorted(not_measurable.items()) if v)
        if reasons:
            lines.append(f"غير قابلة للقياس بسبب مسمى: {reasons}")
    if target_hits.get("of"):
        _th = (f"الأهداف المحققة: {_text(target_hits.get('hit'))} من {_text(target_hits.get('of'))} "
               "(الأساس: السجلات المفعّلة فقط)")
        if target_hits.get("unjudgeable"):
            _th += f" · غير قابلة للحكم: {_text(target_hits.get('unjudgeable'))}"
        lines.append(_th)
    if contract.get("active_partial"):
        lines.append(f"نشطة محققة جزئياً: {_text(contract.get('active_partial'))}")
    if r_block.get("availability") != "MEASURED":
        reason_ar = reason_label_ar(r_block.get("reason")) if r_block.get("reason") else "غير مؤهل"
        lines.append(f"R الإجمالي: غير مؤهل — {reason_ar}")
    _r_excl = {k: n for k, n in (r_block.get('denominator_exclusions') or {}).items() if n}
    if _r_excl:
        lines.append('خارج مقام R: ' + ' · '.join(f"{_C_BUCKET_AR.get(k, 'خانة غير متاحة')}: {_text(n)}" for k, n in _r_excl.items()))
    # F: the equal-split scenario stands visible, separate and outside the
    # denominator — never merged into the official rate.
    _scenario = contract.get("equal_split_scenario") or outcome.get("equal_split_scenario")
    if isinstance(_scenario, Mapping) and _scenario.get("pnl_pct") is not None:
        try:
            _sp = f"{float(_scenario['pnl_pct']):+.2f}%"
        except (TypeError, ValueError):
            _sp = None
        if _sp:
            _n = _scenario.get("count") or _scenario.get("denominator")
            lines.append(f"سيناريو منفصل بتوزيع متساوٍ افتراضي: {_sp}"
                         + (f" على {_text(_n)} توصية" if _n else "")
                         + " (افتراض النظام، خارج النتيجة الرسمية والمقام)")
    return lines


def build_batch_summary(
    summary: Any,
    *,
    allowed_actions: Sequence[str] | None = None,
    callback_data_factory: Callable[[str], str] | None = None,
    extracted_items: Sequence[Any] | None = None,
    contract: Mapping[str, Any] | None = None,
) -> BatchSummaryView:
    """Build a concise user-facing summary without operational identifiers."""

    actions = _normalize_actions(allowed_actions)
    total = _value(summary, "total_records", _value(summary, "total", 0))
    complete = _value(summary, "complete_records", _value(summary, "accepted_records", 0))
    incomplete = _value(summary, "incomplete_records", _value(summary, "partial_count", 0))
    unavailable = _value(summary, "unavailable_records", _value(summary, "failed_records", 0))
    duplicate = _value(summary, "duplicate_records", 0)
    processed = _value(summary, "processed_records", None)
    source_title = _value(summary, "source_title", None)
    period = _value(summary, "period", None)

    lines = ["<b>ملخص معالجة الدفعة</b>"]
    if source_title:
        lines.append(f"المصدر: {_text(source_title)}")
    if period:
        lines.append(f"الفترة: {_text(period)}")
    review_state = _value(summary, "review_state", None)
    if review_state and contract:
        # F: no batch reference on the face; it stays in the record.
        if review_state == "DRY_RUN":
            lines.append("معاينة تاريخية فقط. لم تُعتمد الدفعة ولم تُدخل أدلة ولم تُنشأ توصية حية.")
        elif review_state == "STAGING":
            lines.append("معاينة الاستلام الحالي. لم تُنه الدفعة ولم يتغير وضعها.")
        else:
            lines.append("قراءة تاريخية دون تنفيذ أو تعديل.")
        lines.extend(_c_contract_lines(contract))
        return BatchSummaryView(text="\n".join(lines), reply_markup=_button_markup(actions, callback_data_factory))
    if not total:
        lines.append("لا عينة: لم تُستلم عناصر في هذه الدفعة، فلا نتيجة ولا مقام.")
    elif processed is not None:
        lines.append(f"تمت المعالجة: {_text(processed)} من {_text(total)}")
    else:
        lines.append(f"تم الاستلام: {_text(total)}")
    lines.extend(f"{label}: {_text(value)}" for label, value in
                 (("مكتملة القراءة", complete), ("تحتاج استكمالًا", incomplete),
                  ("تعذر تجهيزها", unavailable)) if value)
    _review_n = sum(1 for _i in (extracted_items or [])
                    if isinstance(_i, Mapping) and _i.get("_needs_review"))
    if _review_n:
        lines.append(f"تحتاج مراجعة: {_text(_review_n)} (بطاقة يدوية موثقة لكل عنصر في بطاقته)")
    closed_n = int(_value(summary, "closed_result_records", 0) or 0)
    if closed_n:
        lines.append(f"تبدو نتائج صفقات مغلقة منشورة: {_text(closed_n)} (لا تُرفض؛ حالة المحاكاة لكل عنصر أدناه)")
    if duplicate:
        lines.append(f"مكررة، سبق تسجيلها من المصدر نفسه: {_text(duplicate)} (لا توصيات جديدة لهذه الرسائل)")
    replay_status = str(_value(summary, "replay_status", "") or "").upper()
    replay_completed = _value(summary, "replay_completed_records", None)
    replay_failed = _value(summary, "replay_failed_records", None)
    replay_pending = _value(summary, "replay_pending_records", None)
    replay_assumed = _value(summary, "replay_market_assumed_records", None)

    if replay_status or any(value is not None for value in (replay_completed, replay_failed, replay_pending)):
        lines.append("")
        lines.append("<b>نتيجة المحاكاة التاريخية:</b>")
        if replay_completed is not None:
            if replay_completed: lines.append(f"مكتملة: {_text(replay_completed)}")
        if replay_failed is not None:
            if replay_failed: lines.append(f"تعذر إكمالها: {_text(replay_failed)}")
        if replay_pending is not None:
            if replay_pending: lines.append(f"تنتظر نتيجة: {_text(replay_pending)}")
        if replay_status == "COMPLETED_UNVERIFIABLE":
            lines.append("⚠️ اكتملت المحاكاة وتم حسم الإغلاق المالي، مع تعذر التحقق الكامل من ترتيب الصفقات اللحظية داخل بعض الشموع.")
        elif replay_status == "COMPLETED":
            lines.append("اكتملت المحاكاة وفق بيانات السوق المتاحة.")
        elif replay_status == "ALREADY_REGISTERED" and duplicate and duplicate == total:
            lines.append("كل الرسائل مسجلة مسبقًا؛ لم تُنشأ توصيات جديدة. حالة المحاكاة تخص السجلات السابقة.")
        elif replay_failed:
            lines.append("تم حفظ الاستخراج؛ بعض النتائج التاريخية لم تكتمل.")
        elif replay_pending:
            lines.append("تم حفظ الاستخراج؛ بعض النتائج التاريخية لم تكتمل بعد.")
        elif (
            replay_status in _LOOKED_NOTHING_SENT_STATUSES
            and _value(summary, "replay_cycle_completed", False) is True
            and replay_completed == 0
            and replay_failed == 0
            and replay_pending == 0
            and not duplicate
            and not _value(summary, "review_required_records", 0)
        ):
            lines.append("لم يُرسل أي عنصر إلى المحاكاة: لا توجد عناصر مؤهلة الآن (قد تكون مسجّلة سابقًا أو تحتاج استكمالًا).")
            if int(incomplete or 0) > 0:
                lines.append("بعض العناصر تحتاج استكمالًا.")
            elif int(_value(summary, "complete_records", 0) or 0) >= int(total or 0):
                lines.append("اكتمل الاستخراج.")
    if contract:
        lines.extend(_c_contract_lines(contract))
    if extracted_items:
        # Stage 6: the summary is a count header; a linked card for every
        # recommendation follows it. No samples hiding the rest.
        lines.extend(["", f"بطاقة لكل توصية تلي هذا الملخص ({len(extracted_items)} بطاقة)، مرتبة بوقت نشرها في المصدر كما في السجل ومربوطة بالرد."])
        for index, item in enumerate([], start=1):
            asset = _value(item, "asset", _value(item, "symbol"))
            side = _value(item, "side", _value(item, "direction"))
            entry = _value(item, "entry", _value(item, "entry_price"))
            stop_loss = _value(item, "stop_loss", _value(item, "sl"))
            targets = _value(item, "targets", _value(item, "take_profits"))
            leverage = _value(item, "leverage")
            leverage_part = f" · رافعة {_text(leverage)}" if leverage else ""
            lines.append(f"{index}. <code>{_text(asset)}</code> · {direction_label_ar(side)} · دخول {_text(entry)} · وقف {_text(stop_loss)}{leverage_part}")
            if _value(item, "_needs_review"):
                lines.append("   ⚠️ تحتاج مراجعة: لم تُطابَق بعض القيم مع نص الرسالة")
            if _value(item, "_closed_result"):
                lines.append("   🔒 تبدو نتيجة صفقة مغلقة منشورة؛ إن حوكيت فمن وقت نشر الرسالة في المصدر (وقت الإشارة الأصلي غير معروف)")
            for _w in (_value(item, "_value_warnings", []) or [])[:2]:
                lines.append(f"   ⚠️ {_text(_w)}")
            duplicate_of = _value(item, "_possible_duplicate_of")
            if duplicate_of:
                lines.append(f"   ⚠️ قد تكون مكررة لصفقة سابقة ({_text(duplicate_of)})")
            if targets:
                lines.append(f"   الأهداف: {_text(_format_targets(targets).replace(chr(10), '، '))}")
            replay = _value(item, "_replay", {}) or {}
            replay_status = replay.get("replay_status")
            if replay_status:
                detail = f"المحاكاة: {_replay_status_ar(replay_status)} · أحداث {_text(replay.get('event_count', 0))}"
                if replay.get("last_event"):
                    detail += f" · آخر حدث {_text(replay_event_label(replay.get('last_event')))}"
                lines.append(f"   {detail}")
    if incomplete or unavailable:
        lines.append("تظهر التفاصيل الكاملة لكل عنصر. لا يوجد زر تعديل بعد: أعد إرسال الرسالة بالقيم الناقصة مكتوبة بوضوح.")
    else:
        if replay_status in {"COMPLETED", "COMPLETED_UNVERIFIABLE"} and not replay_failed and not replay_pending:
            lines.append("اكتملت المعالجة والمحاكاة التاريخية.")
        elif replay_failed or replay_pending:
            lines.append("اكتمل استخراج القيم، وتظهر حالة المحاكاة التاريخية أعلاه.")
        else:
            lines.append("اكتملت المعالجة دون استثناءات ظاهرة.")

    return BatchSummaryView(
        text="\n".join(lines),
        reply_markup=_button_markup(actions, callback_data_factory),
        actions=actions,
    )


__all__ = [
    "BatchSummaryView",
    "CardAction",
    "TelegramCardView",
    "VisualCardState",
    "build_batch_summary",
    "build_card",
    "build_single_result_card",
]
