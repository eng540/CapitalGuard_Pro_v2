"""Unified manual card (plan stage 6): the documented human exit for one
failed individual reading.

One card per recommendation, whatever the failure: an incomplete AI
reading, a provider failure (declared wait/unavailable — never a local
reading), a message that is not a recommendation, or a contradiction. The
card shows the asset, the source and original publish time, what was read
and what is missing, with no silent filling. Every human value is
``user_corrected`` with the correcting user, the time, and the before/after
pair preserved; the manual result is labelled and stays outside the
official analyst denominator (a separate declared manual denominator).
Only the record owner (or an explicitly authorized corrector) may correct
it — nobody improves another analyst's record by hand. Draft, cancel and
resume are explicit states; preview precedes simulation. Collective audit
never uses this card (stage 7: split denominator instead).

Local code here only labels, blocks and records provenance; it never
interprets the source text and never invents a value.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional

from .correction_blockers import correction_blockers, share_distribution

AI_INCOMPLETE = "AI_INCOMPLETE"
PROVIDER_FAILURE = "PROVIDER_FAILURE"
NOT_A_RECOMMENDATION = "NOT_A_RECOMMENDATION"
CONTRADICTION = "CONTRADICTION"
MANUAL_CARD_KINDS = (AI_INCOMPLETE, PROVIDER_FAILURE, NOT_A_RECOMMENDATION, CONTRADICTION)

_KIND_AR = {
    AI_INCOMPLETE: "قراءة الذكاء ناقصة: أكمل القيم الناقصة يدوياً أو اتركها كما هي",
    PROVIDER_FAILURE: "تعذر مزود القراءة: انتظر وأعد المحاولة لاحقاً، أو أدخل القيم يدوياً بتوثيق",
    NOT_A_RECOMMENDATION: "هذه الرسالة ليست توصية قابلة للمحاكاة كما قُرئت",
    CONTRADICTION: "في القراءة تناقض يجب حسمه قبل أي محاكاة",
}

# Fields a human may document on the card. Anything else is not a value of
# the recommendation and cannot be smuggled in through the card.
CORRECTABLE_FIELDS = (
    "asset", "market", "side", "entry", "entry_high", "entry_terms",
    "stop_loss", "stop_close", "targets", "leverage", "timeframe",
    "order_type", "plans",
)

DRAFT = "DRAFT"
PREVIEW = "PREVIEW"
CONFIRMED = "CONFIRMED"
CANCELLED = "CANCELLED"


def _now_iso(now: Optional[datetime] = None) -> str:
    return (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()


def build_manual_card(*, kind: str, source: Mapping[str, Any],
                      read_values: Optional[Mapping[str, Any]] = None,
                      missing_fields: Optional[List[str]] = None,
                      owner_id: Any = None, receipt_id: Any = None) -> Dict[str, Any]:
    """One manual card for one failed reading. ``source`` carries the proven
    channel identity and original publish time; ``read_values`` is exactly
    what the AI read (absent stays absent)."""
    if kind not in MANUAL_CARD_KINDS:
        raise ValueError(f"unknown manual card kind: {kind!r}")
    read = {k: v for k, v in dict(read_values or {}).items() if v not in (None, "", [])}
    missing = list(missing_fields) if missing_fields is not None else [
        f for f in ("asset", "market", "side", "entry", "stop_loss", "targets") if f not in read]
    return {
        "kind": kind,
        "kind_ar": _KIND_AR[kind],
        "state": DRAFT,
        "receipt_id": receipt_id,
        "owner_id": owner_id,
        "source": {
            "channel_id": source.get("channel_id") or (source.get("channel_info") or {}).get("id"),
            "channel_title": source.get("channel_title") or (source.get("channel_info") or {}).get("title"),
            "message_id": source.get("message_id"),
            "published_at": source.get("published_at") or source.get("message_date"),
        },
        "read_values": read,
        "missing_fields": missing,
        "values": dict(read),
        "provenance": [],
        # A manual result never enters the official analyst denominator.
        "reader_version": "user_corrected",
        "denominator": "MANUAL_SEPARATE",
        "official_denominator": False,
        "result_label_ar": "نتيجة يدوية موثقة المصدر — خارج مقام المحلل الرسمي",
    }


def _may_correct(card: Mapping[str, Any], user_id: Any, authorized_corrector_ids=()) -> bool:
    if user_id is None:
        return False
    return user_id == card.get("owner_id") or user_id in set(authorized_corrector_ids or ())


def apply_manual_correction(card: Dict[str, Any], values: Mapping[str, Any], *,
                            user_id: Any, authorized_corrector_ids=(),
                            now: Optional[datetime] = None) -> Dict[str, Any]:
    """Record documented human values on the card (draft state).

    Each changed value keeps its before/after pair with the correcting user
    and time. Refuses: a corrector without authority over this record, a
    cancelled/confirmed card, and any field outside the correctable set.
    Returns the card; consistency blockers are reported, not hidden, via
    ``preview_manual_card``."""
    if card.get("state") in (CANCELLED, CONFIRMED):
        raise ValueError("بطاقة يدوية مغلقة: لا تعديل بعد الإلغاء أو التأكيد.")
    if not _may_correct(card, user_id, authorized_corrector_ids):
        raise PermissionError("لا صلاحية لتصحيح سجل غيرك يدوياً.")
    unknown = [k for k in values if k not in CORRECTABLE_FIELDS]
    if unknown:
        raise ValueError("حقول غير قابلة للتصحيح اليدوي: " + "، ".join(sorted(unknown)))
    stamp = _now_iso(now)
    for field, after in values.items():
        before = card["values"].get(field)
        if before == after:
            continue
        card["provenance"].append({
            "field": field, "before": before, "after": after,
            "source": "user_corrected", "user_id": user_id, "at": stamp,
        })
        if after in (None, ""):
            card["values"].pop(field, None)
        else:
            card["values"][field] = after
    card["missing_fields"] = [
        f for f in ("asset", "market", "side", "entry", "stop_loss", "targets")
        if card["values"].get(f) in (None, "", [])]
    card["state"] = DRAFT
    return card


def preview_manual_card(card: Dict[str, Any]) -> Dict[str, Any]:
    """Preview before simulation: the one correction gate decides, the
    declared distribution (stated/partial/unknown) travels with it, and the
    manual denominator separation is explicit. No value is filled here."""
    preview = dict(card["values"])
    preview.setdefault("channel_info", {"id": card["source"].get("channel_id")})
    preview.setdefault("message_date", card["source"].get("published_at"))
    blockers = correction_blockers(preview)
    if not blockers:
        card["state"] = PREVIEW
    return {
        "blockers": blockers,
        "ready": not blockers,
        "distribution": share_distribution(preview),
        "denominator": card["denominator"],
        "official_denominator": False,
        "provenance": list(card["provenance"]),
        "values": preview,
    }


def confirm_manual_card(card: Dict[str, Any], *, user_id: Any,
                        authorized_corrector_ids=()) -> Dict[str, Any]:
    """Confirm only from a clean preview, by an authorized corrector."""
    if not _may_correct(card, user_id, authorized_corrector_ids):
        raise PermissionError("لا صلاحية لتأكيد تصحيح سجل غيرك.")
    result = preview_manual_card(card)
    if result["blockers"]:
        raise ValueError(result["blockers"][0])
    card["state"] = CONFIRMED
    return {**result, "state": CONFIRMED, "reading_source": "user_corrected",
            "reader_version": "user_corrected"}


def cancel_manual_card(card: Dict[str, Any]) -> Dict[str, Any]:
    card["state"] = CANCELLED
    return card


def resume_manual_card(card: Dict[str, Any]) -> Dict[str, Any]:
    """Resume a draft/preview card with its provenance intact; a confirmed
    card is a record and never reopens silently."""
    if card.get("state") == CONFIRMED:
        raise ValueError("بطاقة مؤكدة: سجل موثق لا يُستأنف للتعديل.")
    card["state"] = DRAFT
    return card


def duplicate_identity(*, proven_identity: bool, already_registered: bool = False,
                       seen_blocked: bool = False, edited: bool = False) -> Dict[str, Any]:
    """Explicit duplicate identity, only on proven identity.

    Without a proven source identity (channel + message + edit fingerprint)
    the state is UNKNOWN — never declared a duplicate on resemblance."""
    if not proven_identity:
        state, label = "UNKNOWN", "هوية المصدر غير مثبتة: لا حكم تكرار"
    elif edited:
        state, label = "EDITED", "رسالة معدّلة بهوية مثبتة: تُعامل بنسختها المعدّلة الموثقة"
    elif already_registered:
        state, label = "DUPLICATE", "مكررة: سبق تسجيلها من المصدر نفسه، لا توصية جديدة"
    elif seen_blocked:
        state, label = "SEEN_BLOCKED", "شوهدت سابقاً ومحجوبة بسبب مسمى، لا تسجيل جديد"
    else:
        state, label = "NEW", "جديدة بهوية مصدر مثبتة"
    return {"state": state, "label_ar": label, "proven_identity": bool(proven_identity)}


_FIELD_AR = {
    "asset": "الأصل", "market": "السوق", "side": "الاتجاه", "entry": "الدخول",
    "entry_high": "حافة منطقة الدخول", "entry_terms": "مستويات الدخول",
    "stop_loss": "وقف الخسارة Stop Loss", "stop_close": "شرط الوقف",
    "targets": "الأهداف", "leverage": "الرافعة Leverage",
    "timeframe": "الإطار الزمني", "order_type": "نوع الأمر", "plans": "الخطط",
}


def render_manual_card_ar(card: Mapping[str, Any]) -> str:
    """Clean Arabic card: result and documented values only, no internal
    codes, no work statement. What was read and what is missing are both
    named; a provider failure says wait/retry, never a local reading."""
    lines = ["<b>بطاقة إدخال يدوي موثقة</b>", card.get("kind_ar") or ""]
    source = card.get("source") or {}
    if source.get("channel_title"):
        lines.append(f"المصدر: {source['channel_title']}")
    if source.get("published_at"):
        lines.append(f"وقت النشر الأصلي: {source['published_at']}")
    values = card.get("values") or {}
    if values.get("asset"):
        side = {"LONG": "شراء LONG", "SHORT": "بيع SHORT"}.get(str(values.get("side") or "").upper(), "")
        market = {"SPOT": "فوري Spot", "FUTURES": "العقود الآجلة Futures"}.get(
            str(values.get("market") or "").strip().upper(), "")
        lines.append(" · ".join(p for p in (str(values["asset"]), side, market) if p))
    read = card.get("read_values") or {}
    if read:
        lines.append("قُرئ: " + "، ".join(_FIELD_AR.get(k, k) for k in read))
    missing = card.get("missing_fields") or []
    if missing:
        lines.append("ناقص: " + "، ".join(_FIELD_AR.get(k, k) for k in missing))
    for entry in card.get("provenance") or []:
        lines.append(
            f"صُحّح {_FIELD_AR.get(entry['field'], entry['field'])}: "
            f"{entry['before']} ← {entry['after']} (تصحيح موثق)")
    lines.append(card.get("result_label_ar") or "")
    return "\n".join(line for line in lines if line)


def manual_card_descriptor(*, metadata: Optional[Mapping[str, Any]] = None,
                           canonical: Optional[Mapping[str, Any]] = None,
                           missing_fields: Optional[List[str]] = None,
                           conflicting_fields: Optional[List[str]] = None,
                           owner_id: Any = None, receipt_id: Any = None,
                           source: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """The one manual-card descriptor both surfaces render (bot button
    screen and Web screen): failure kind, what was read, what is missing,
    and the separate manual denominator. No value is filled here."""
    meta = dict(metadata or {})
    routing = meta.get("ai_routing") if isinstance(meta.get("ai_routing"), Mapping) else {}
    failure = str(meta.get("ai_read_failure", {}).get("class") if isinstance(meta.get("ai_read_failure"), Mapping)
                  else routing.get("failure_class") or "")
    if conflicting_fields:
        kind = CONTRADICTION
    elif failure:
        kind = PROVIDER_FAILURE
    elif str(meta.get("classification") or "").upper() in ("ANALYSIS", "NOT_A_RECOMMENDATION", "NON_SIGNAL"):
        kind = NOT_A_RECOMMENDATION
    else:
        kind = AI_INCOMPLETE
    card = build_manual_card(
        kind=kind, source=dict(source or meta.get("source") or {}),
        read_values=dict(canonical or {}), missing_fields=missing_fields,
        owner_id=owner_id, receipt_id=receipt_id)
    return {**card, "available": True,
            "button_ar": "بطاقة يدوية موثقة",
            "screen_ar": render_manual_card_ar(card)}
