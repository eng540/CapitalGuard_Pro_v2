"""Arabic display presentation shared by user-facing surfaces.

One rule governs identity here: a reference is shown only when it is a real,
allocated display/public reference.  A value manufactured from an internal row
or account id (``REC-<id>``, ``TRD-<id>``, ``#<id>`` and friends) is not a
reference, however public it looks, so it is rejected and the caller shows
«المرجع غير متاح» instead.  Transport keys (callback data, deep-link tokens)
are not display text and are untouched by this module.

Allocated references that must keep working:
- opaque public refs such as ``REC-<26 hex>`` / ``TRD-<26 hex>``;
- scoped display refs such as ``AN-000001/R-000013`` and ``USR-000001/T-000004``
  (the owner code alone, ``AN-000001``, is not a record reference);
- scoped sequence refs such as ``R-000013`` / ``#R-000013``.
"""
from __future__ import annotations

import re
from typing import Any

__all__ = [
    "UNAVAILABLE_REF_AR",
    "qualified_display_ref",
    "qualified_owner_code",
    "scoped_display_ref",
    "display_ref_or_unavailable",
    "status_label_ar",
    "direction_label_ar",
    "reason_label_ar",
    "event_label_ar",
    "OWNER_ONLY_EVENT_TYPES",
    "is_owner_only_event",
    "mode_label_ar",
    "source_label_ar",
    "plan_event_clock",
    "is_plan_event",
]

UNAVAILABLE_REF_AR = "المرجع غير متاح"

# Prefixes whose ``-<digits>`` form is manufactured from an internal id when it
# stands alone as a record reference.  ``AN``/``USR`` are real owner codes, but
# alone they identify an account, not a record, and the fallback form built
# from ``analyst_id``/``user_id`` is indistinguishable from an allocated code.
_MANUFACTURED_PREFIXES = ("REC", "TRD", "AN", "USR", "TR", "UT", "BATCH", "LEGACY")
_MANUFACTURED_RE = re.compile(
    r"(?:" + "|".join(_MANUFACTURED_PREFIXES) + r")-[0-9]+", re.IGNORECASE
)
_SCOPED_TAIL_RE = re.compile(r"[RT]-[0-9]+", re.IGNORECASE)


def _raw_text(value: Any) -> str | None:
    if value is None or isinstance(value, bool) or isinstance(value, (int, float)):
        return None
    text = str(getattr(value, "value", value)).strip()
    return text or None


def qualified_display_ref(value: Any) -> str | None:
    """Return ``value`` if it is a qualified display reference, else ``None``.

    Rejects manufactured patterns ``REC/TRD/AN/USR/TR/UT/BATCH/legacy-<digits>``
    and ``#<id>`` (and a bare numeric id), empty/non-text values, and anything
    containing whitespace or markup characters.  A scoped ref whose head is an
    owner code (``AN-…/R-…``, ``USR-…/T-…``) is qualified; a manufactured head
    of any other kind, or a manufactured segment anywhere, is not.
    """
    text = _raw_text(value)
    if text is None:
        return None
    if any(ch.isspace() for ch in text) or any(ch in text for ch in '<>"\''):
        return None
    if re.fullmatch(r"#?[0-9]+", text):
        return None
    if _MANUFACTURED_RE.fullmatch(text):
        return None
    if "/" in text:
        head, _, tail = text.partition("/")
        if _MANUFACTURED_RE.fullmatch(head):
            # Only an allocated owner code scoping a record sequence qualifies.
            if head.split("-", 1)[0].upper() in {"AN", "USR"} and _SCOPED_TAIL_RE.fullmatch(tail):
                return text
            return None
        if any(_MANUFACTURED_RE.fullmatch(segment) for segment in text.split("/")[1:]):
            return None
    return text


_OWNER_CODE_RE = re.compile(r"(AN|USR|CH)-[0-9]{6,}", re.IGNORECASE)


def qualified_owner_code(value: Any, *prefixes: str) -> str | None:
    """Allocated owner/channel code (``AN-000001``/``USR-000001``/``CH-000001``).

    This is the correct path for a stored ``analyst_code``/``user_code``/
    ``channel_code``: the code alone is an account/channel identity, not a
    record reference, so ``qualified_display_ref`` rightly rejects it, but a
    value read from the allocated code column in its allocated shape is real
    identity and must display (and scope a record sequence).  Anything else
    (manufactured from a row id, wrong prefix, malformed) is ``None``.
    """
    text = _raw_text(value)
    if text is None or _OWNER_CODE_RE.fullmatch(text) is None:
        return None
    if prefixes and text.split("-", 1)[0].upper() not in {p.upper() for p in prefixes}:
        return None
    return text


def scoped_display_ref(owner_code: Any, kind: str, sequence: Any) -> str | None:
    """Scoped record ref ``USR-000001/T-000004`` from allocated parts, or None."""
    code = qualified_owner_code(owner_code, "AN", "USR")
    if code is None or kind.upper() not in {"R", "T"}:
        return None
    if isinstance(sequence, bool) or not isinstance(sequence, int) or sequence < 0:
        return None
    return qualified_display_ref(f"{code}/{kind.upper()}-{sequence:06d}")


def display_ref_or_unavailable(*values: Any) -> str:
    """First qualified reference among ``values``, else «المرجع غير متاح»."""
    for value in values:
        qualified = qualified_display_ref(value)
        if qualified is not None:
            return qualified
    return UNAVAILABLE_REF_AR


def _key(value: Any) -> str:
    text = _raw_text(value)
    return text.upper() if text else ""


_STATUS_LABELS_AR = {
    "PENDING": "بانتظار التفعيل",
    "PENDING_ACTIVATION": "بانتظار التفعيل",
    "WATCHLIST": "قيد المتابعة",
    "ACTIVE": "توصية مفعّلة",
    "ACTIVATED": "مفعّلة",
    "CLOSED": "توصية مغلقة",
    "CANCELLED": "أُلغيت",
    "CANCELED": "أُلغيت",
    "INVALIDATED": "أُبطلت قبل التفعيل",
    "REVERSED_BEFORE_ENTRY": "أُلغيت قبل التفعيل",
    "ADMINISTRATIVE_CLOSE": "إغلاق إداري دون نتيجة سوق",
    "OPEN": "مفتوحة",
    "DRY_RUN": "فحص دون تنفيذ",
    "STAGED": "مُجهّزة للمراجعة",
    "VALIDATED": "تم التحقق",
    "PENDING_REVIEW": "بانتظار المراجعة",
    "APPROVED": "معتمدة",
    "REJECTED": "مرفوضة",
    "IMPORTED": "مستوردة",
    "RECEIVED": "مستلمة",
    "COMPLETED": "مكتملة",
    "FAILED": "فشلت",
    "READING": "جارٍ القراءة",
    "FINISHED": "انتهت",
    # Historical batch / receipt states (known values, never "unavailable").
    "REVIEW_REQUIRED": "بانتظار مراجعة المالك",
    "OWNER_REVIEW_REQUIRED": "بانتظار مراجعة المالك",
    "EVIDENCE_INGESTED": "استُوعبت الأدلة",
    "QUEUED": "في قائمة الانتظار",
    "STAGING": "قيد التجهيز",
    "INTERRUPTED": "توقفت قبل الاكتمال",
    "SOURCE_INCOMPLETE": "المصدر غير مكتمل",
    "AUDIT_SCOPE": "نطاق تدقيق القناة",
    "TRACK_ONLY": "تتبع فقط",
    "DISMISSED": "تم تجاهلها",
    "AWAITING_AI_READ": "بانتظار القراءة",
    "DUPLICATE": "مكررة",
    "INGESTED": "استُوعبت",
    "REJECTED_CHANNEL": "رُفضت: قناة غير مطابقة",
    "REJECTED_ORIGIN": "رُفضت: المنشأ غير قابل للتحقق",
    "REJECTED_PLAN_LIMIT": "رُفضت: بلغت حد الخطة",
    "REJECTED_TIMESTAMP": "رُفضت: وقت غير صالح",
    # Reported-outcome reconciliation states (source result vs price move).
    "MATCH": "مطابقة لحركة السعر",
    "MISMATCH": "غير مطابقة لحركة السعر",
    "UNVERIFIABLE": "غير قابلة للتحقق",
}


def status_label_ar(value: Any) -> str:
    """Arabic status label; an unknown status is named unavailable, never raw."""
    return _STATUS_LABELS_AR.get(_key(value), "الحالة غير متاحة")


# Owner-only system events (owner decision 2026-12-30 08:04): feed /
# evidence gaps, degradation and recovery are the system owner's alone
# and never reach users, analysts or followers in cards, notices or
# Web. The durable event row stays in the database for owner/audit;
# every non-owner event feed filters these types out server-side.
OWNER_ONLY_EVENT_TYPES = frozenset({"PLAN_EVIDENCE_HELD"})


def is_owner_only_event(value: Any) -> bool:
    """True for a system-gap event only the owner (admin) may see."""
    return _key(value) in OWNER_ONLY_EVENT_TYPES


_EVENT_LABELS_AR = {
    "CREATED": "أُنشئت",
    "CREATED_PENDING": "أُنشئت بانتظار التفعيل",
    "CREATED_ACTIVE": "أُنشئت مفعّلة",
    "FORWARDED": "سُجّلت من رسالة موجّهة",
    "PENDING_REMINDER_SENT": "إرسال تذكير بانتظار التفعيل",
    "WATCH_STOP_TOUCHED": "انتهت المراقبة ببلوغ وقف الخسارة",
    "WATCH_TARGET_REACHED": "انتهت المراقبة ببلوغ الهدف الأخير",
    "WATCH_EXPIRED": "انتهت مدة المراقبة",
    "WATCH_CANCELLED": "أُنهيت المراقبة",
    "WATCH_REPLAY_PARTIAL": "فحص تاريخي جزئي للمراقبة",
    "RETRO_CANCELLED": "إلغاء بتسوية تاريخية دون دخول",
    "TARGETS_UPDATED": "تحديث الأهداف",
    "ENTRY_UPDATED": "تحديث سعر الدخول",
    "CORRECTION": "تصحيح موثّق",
    "CORRECTED": "تصحيح موثّق",
    "MANUAL_CORRECTION": "تصحيح يدوي موثّق",
    "DATA_CORRECTED": "تصحيح بيانات موثّق",
    "ACTIVATED": "تفعيل الدخول",
    "SL_HIT": "بلوغ وقف الخسارة",
    "PARTIAL": "إغلاق جزئي",
    "PARTIAL_EXIT": "إغلاق جزئي",
    "FINAL_CLOSE": "إغلاق التوصية",
    "MANUAL_CLOSE": "إغلاق يدوي",
    "ADMINISTRATIVE_CLOSE": "إغلاق إداري",
    "PENDING_CANCELLED": "إلغاء قبل التفعيل",
    "INVALIDATED": "إبطال قبل التفعيل",
    "REVERSED_BEFORE_ENTRY": "إلغاء قبل التفعيل",
    "TP_UPDATED": "تحديث الأهداف",
    "SOURCE_TARGETS_UPDATED": "تحديث أهداف المصدر",
    "SOURCE_CLOSED": "إغلاق المصدر",
    "RETRO_SETTLED": "تسوية تاريخية",
    "PROFIT_STOP_HIT": "بلوغ وقف الربح",
    "TIME_BASED_CLOSE": "إغلاق بانتهاء المدة",
    # UserTrade tracking lifecycle (creation_service / lifecycle_service):
    # /events must name them, not fall back to the generic recorded event.
    "TRACKING_STARTED": "بدء متابعة التوصية",
    "WATCH_CONVERTED": "تحويل المتابعة إلى صفقة شخصية",
    # Every event type a writer in src can record on a recommendation or
    # user-trade ledger (item 20): /events and the record page must name
    # each one; only a genuinely unknown future type stays generic.
    "DATA_UPDATED": "تحديث بيانات التوصية",
    "ENTRY_LEG_FILLED": "تنفيذ جزء من الدخول",
    "EXPIRED": "انتهت الصلاحية دون دخول",
    "LEGACY_SETTLEMENT_UNPROVEN": "تسوية قديمة غير مثبتة",
    "LOGGED_DIRECT_INPUT": "تسجيل صفقة مباشرة",
    "MANUAL_PARTIAL_CLOSE": "إغلاق جزئي يدوي",
    "MANUAL_PENDING_ENTRY_UPDATED": "تعديل سعر الدخول يدوياً",
    "MANUAL_STOP_MOVED_TO_BREAKEVEN": "نقل الوقف إلى التعادل يدوياً",
    "PLAN_EVIDENCE_HELD": "تعليق أدلة الخطة",
    "PRIVATE_NOTICE_INTENT": "نية إشعار خاص",
    "PROTECTION_UPDATED": "تحديث الحماية",
    "SL_UPDATED": "تحديث وقف الخسارة",
    "SOURCE_PARTIAL": "إغلاق جزئي تبعاً للمصدر",
    "SOURCE_SL_UPDATED": "تحديث وقف المصدر",
    "SOURCE_CANCELLED": "إلغاء تبعاً للمصدر",
    "TRACKED_REMINDER_SENT": "إرسال تذكير المتابعة",
    "WATCH_EXPIRY_WARNING_SENT": "تحذير انتهاء المتابعة",
    "RECOMMENDATION_AUDIT_ELIGIBLE": "أهلية تدقيق التوصية",
    "RECOMMENDATION_AUDIT_AMENDED": "تعديل تدقيق التوصية",
    "VERIFIED_REPLAY_CLOSURE": "إغلاق بإعادة تاريخية موثقة",
    "VERIFIED_ORDERED_SPOT_RECONCILIATION": "مطابقة Spot مرتبة موثقة",
    "AMBIGUOUS": "التباس في ترتيب الأحداث",
    "SL": "بلوغ وقف الخسارة",
}


def direction_label_ar(value: Any) -> str:
    """Bilingual direction label (owner rule: Arabic + English together).

    ``LONG``/``BUY`` -> «شراء LONG», ``SHORT``/``SELL`` -> «بيع SHORT``; an
    unknown or missing direction is named unavailable, never printed raw.
    """
    key = _key(value)
    if key in {"LONG", "BUY"}:
        return "شراء LONG"
    if key in {"SHORT", "SELL"}:
        return "بيع SHORT"
    return "الاتجاه غير متاح"


_REASON_LABELS_AR = {
    "SHARES_INVALID": "حصص إغلاق غير صالحة",
    "SHARES_UNKNOWN": "حصص إغلاق غير معروفة",
    "NO_MEASUREMENT": "لا قياس متاح",
    "NO_RESULT": "لا نتيجة موثقة",
    "EXITS_INCOMPLETE": "مخارج غير مكتملة",
    "INVALID_VALUE": "قيمة غير صالحة",
    "UNPARSABLE_VALUE": "قيمة غير قابلة للقراءة",
    "INVALID_DERIVATION_INPUT": "مدخلات اشتقاق غير صالحة",
    "PARTIAL_REALIZED_ONLY": "تحقق جزئي فقط",
    "INCOMPLETE_ALLOCATION": "توزيع غير مكتمل",
    "AMBIGUOUS": "التباس في الترتيب",
    "RISK_UNCALCULABLE": "المخاطرة غير قابلة للحساب: الدخول يساوي الوقف",
    "NOT_ENTERED": "لم تُفعَّل بعد",
    "NO_MEASURABLE_CLOSED": "لا نتائج مغلقة مقاسة",
    "INCOMPLETE_RESULTS": "النتائج المشمولة غير مكتملة",
    "RISK_SERIES_NOT_STORED": "لا سلسلة مخاطر مخزنة للتجميع",
    "MIXED_BASES": "أسس النتائج غير موحدة",
}


def reason_label_ar(value: Any) -> str:
    """Arabic name for a not-measurable / ineligibility reason code.

    Reason codes are internal vocabulary: a known code gets its Arabic name
    and an unknown code is named unavailable, never echoed raw.
    """
    return _REASON_LABELS_AR.get(_key(value), "سبب غير متاح")


def event_label_ar(value: Any) -> str:
    """Arabic event label, including ``TP<n>_HIT``; unknown events stay generic."""
    key = _key(value)
    target = re.fullmatch(r"(?:WATCH_)?TP([1-9][0-9]{0,2})(?:_HIT)?", key)
    if target:
        return f"تحقّق الهدف {target[1]}"
    entry = re.fullmatch(r"ENTRY([1-9][0-9]{0,2})", key)
    if entry:
        return f"تنفيذ الدخول {entry[1]}"
    return _EVENT_LABELS_AR.get(key, "حدث مسجّل")


_MODE_LABELS_AR = {
    "AUTO": "تلقائي",
    "MANUAL": "يدوي",
    "SYSTEM": "نظامي",
    "ADMINISTRATIVE": "إداري",
    "TRAILING": "وقف متحرك",
    "REPLAY": "إعادة تاريخية مرتبة",
    "HISTORICAL_REPLAY": "إعادة تاريخية مرتبة",
    "MARKET": "سوقي",
    "LIMIT": "حدّي",
    "DIRECT_INPUT": "سجل صفقاتي",
    # Ordered native engines (zone/weighted plan, limit, breakout): the
    # mode stored on every plan event; it must name itself, never fall
    # back to «وضع غير متاح» (reviewer item 18, 2026-12-29).
    "NATIVE_PLAN": "خطة منطقة مرتبة",
    "NATIVE_LIMIT": "دخول حدّي مرتب",
    "NATIVE_BREAKOUT": "اختراق مرتب",
    "BREAK_EVEN": "نقل الوقف إلى التعادل",
    # Explicit continuum activation (lifecycle_service.activate_pending_async
    # writes this mode on the ACTIVATED event and its notice).
    "EXPLICIT_CONTINUUM": "تفعيل صريح عند بلوغ الدخول",
}


def mode_label_ar(value: Any) -> str | None:
    """Arabic mode label, or ``None`` when the mode has no approved display
    name (the caller omits it rather than printing the raw mode)."""
    return _MODE_LABELS_AR.get(_key(value))


_SOURCE_LABELS_AR = {
    "DIRECT_INPUT": "سجل صفقاتي",
    "TRACKED_RECOMMENDATION": "توصية متابَعة",
    "ANALYST_RECOMMENDATION": "توصية محلل",
}


def source_label_ar(value: Any) -> str:
    """Arabic source-kind label; unknown kinds stay generic, never raw."""
    return _SOURCE_LABELS_AR.get(_key(value), "توصية مسجّلة")


# Aliases used by the Arabic presenter surfaces (single implementation above).
def arabic_status_label(value):
    return status_label_ar(value) or "حالة غير متاحة"


def arabic_event_label(value):
    return event_label_ar(value) or "حدث مسجّل"


def arabic_mode_label(value):
    return mode_label_ar(value) or "وضع غير متاح"


_PLAN_CLOCK_BASIS_AR = {
    "VENUE_POINT": "نقطة تداول في المنصة",
    "FINAL_CANDLE_END": "نهاية الشمعة الختامية",
}


def plan_event_clock(data: Any) -> dict | None:
    """Validated ordered-plan event clock from stored ``plan_venue_clock``.

    Returns ``{"utc": iso, "basis": ..., "basis_ar": ...}`` only for a
    stored clock with a known basis and a parseable UTC instant; anything
    else is ``None`` (the caller then declares the event time unproven
    and shows the persistence time separately, never as the event time).
    """
    if not isinstance(data, dict):
        return None
    clock = data.get("plan_venue_clock")
    if not isinstance(clock, dict):
        return None
    basis = clock.get("basis")
    stamp = clock.get("utc")
    if basis not in _PLAN_CLOCK_BASIS_AR or not isinstance(stamp, str):
        return None
    try:
        from datetime import datetime, timedelta

        when = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return None
    if when.utcoffset() != timedelta(0):
        return None
    return {"utc": when.isoformat(), "basis": basis,
            "basis_ar": _PLAN_CLOCK_BASIS_AR[basis]}


def is_plan_event(data: Any) -> bool:
    """True when stored event data belongs to an ordered native engine."""
    if not isinstance(data, dict):
        return False
    mode = str(data.get("mode") or "").upper()
    return mode.startswith("NATIVE_") or "plan_effect" in data or "plan_venue_clock" in data


# --- Channel face dictionary (owner-approved face 2k, 2026-12-23) ---
# One dictionary for every channel-face word: status, close reason and the
# terminal pre-entry states. Surfaces never invent a second wording for the
# same meaning; unknown values return None and the caller omits or declares
# unproven, never prints a raw internal code.
FACE_STATUS_LABELS = {
    "PENDING": "Pending",
    "ACTIVE": "Active",
    "CLOSED": "Closed",
    "CANCELLED": "Cancelled before entry",
    "EXPIRED": "Expired without entry",
    "INVALIDATED": "Invalidated before entry",
    "ADMINISTRATIVE": "Closed administratively",
    "UNPROVEN": "Closed · Result Unproven",
}

FACE_CLOSE_REASON_LABELS = {
    "TARGETS": "Take Profit",
    "STOP": "Stop Loss",
    "TRAILING": "Trailing Stop",
    "PROFIT_STOP": "Profit Stop",
    "MANUAL": "Manual",
    "TIME_BASED": "Time Based",
}

FACE_MARKET_LABELS = {"SPOT": "Spot", "FUTURES": "Futures"}


def face_status_label(value: Any) -> str | None:
    return FACE_STATUS_LABELS.get(_key(value))


def face_close_reason_label(value: Any) -> str | None:
    return FACE_CLOSE_REASON_LABELS.get(_key(value))


def face_market_label(value: Any) -> str | None:
    return FACE_MARKET_LABELS.get(_key(value))
