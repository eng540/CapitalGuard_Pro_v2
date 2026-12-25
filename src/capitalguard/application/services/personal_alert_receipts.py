"""Outputs E: «تنبيهاتي» by user meaning, from the one durable box.

Every private notice C writes (target, stop, trailing stop, close,
activation, cancellation, partial, analyst edit, publish receipt,
delivery alarm, post-edit watch) is reflected here by what happened to
the user's recommendation — with its share and remaining size when the
notice itself declared them — not as bare sending receipts for three
kinds. Delivery failure is an explicit state with its next step, and
``read_at`` is a real recipient action (mark-read below), never
inferred from sending or from opening the page. No web push, no unread
badge and no live update here: those are post-launch H.
"""
import re
from datetime import datetime, timezone

from sqlalchemy import func, or_, select, update

from capitalguard.application.services.channel_post_edit_audit import ABSENCE_ALERT, ALERT
from capitalguard.infrastructure.db.models import PublicationDelivery, Recommendation, UserTrade
from capitalguard.infrastructure.db.models.publication_delivery import PublicationDeliveryOperation
from capitalguard.infrastructure.db.plan_projection import scalar_user_trade_projection

LIMIT = 100
SCHEMA_VERSION = "personal-alerts.2"
_SUPERSEDED = "SUPERSEDED_BY_NEWER_EVENT"
_STATE_LABEL = {
    "PENDING": "بانتظار الإرسال",
    "PROCESSING": "قيد الإرسال",
    "SENT": "وصل إلى تيليجرام",
    "RETRY": "إعادة إرسال مجدولة",
    "FAILED": "فشل الإرسال",
}
_FAILURE_STEP_AR = "لم يصل هذا التنبيه إلى تيليجرام؛ سجل التوصية محدّث، وراجع حالة التسليم ثم أعد الإرسال من مسار الحالة."
_TAG = re.compile(r"<[^>]+>")
# Identity/work lines of the private notice text never reach the face.
_DROP_LINE = re.compile(r"^(🆔|📝|📡|🔗|⚙️)")


def _utc(value):
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)  # Core DB stores UTC; SQLite returns naive instants.
    return value.astimezone(timezone.utc).isoformat()


def _public_ref(value):
    return value if (isinstance(value, str) and 0 < len(value) <= 40 and value.strip() == value
                     and not any(ord(c) < 32 or ord(c) == 127 for c in value)) else None


def _plain_lines(text):
    lines = []
    for raw in str(text or "").splitlines():
        line = _TAG.sub("", raw).strip()
        if line and not _DROP_LINE.match(line):
            lines.append(line)
    return lines


def classify_alert(operation, payload, text):
    """User-meaning kind for every C private-notice type."""
    notice_kind = (payload or {}).get("notice_kind")
    if operation == ALERT:
        return "post_edit", "رصد تعديل منشور"
    if operation == ABSENCE_ALERT:
        return "post_absence", "تعذّر الوصول إلى منشور"
    if operation == PublicationDeliveryOperation.DELIVERY_ALERT.value:
        return "delivery_alarm", "إنذار تسليم"
    if notice_kind == "publish_receipt":
        return "publish_receipt", "إيصال نشر"
    if notice_kind == "analyst_edit":
        return "analyst_edit", "تعديل على التوصية"
    body = text or ""
    if "الوقف المتحرك" in body:
        return "trailing_stop", "الوقف المتحرك"
    if "الهدف الأخير" in body:
        return "final_target", "الهدف الأخير والإغلاق"
    if re.search(r"تحقّق الهدف|تحقق الهدف|TP\d", body):
        return "target", "تحقّق هدف"
    if "إغلاق جزئي" in body or "أُغلق جزء" in body or "أغلق جزء" in body:
        return "partial", "إغلاق جزئي"
    if "عند الوقف" in body or "وقف الخسارة" in body and ("أُغلق" in body or "أغلق" in body):
        return "stop", "بلوغ الوقف"
    if "أُلغيت" in body or "أُلغي" in body or "أُبطلت" in body or "إلغاء" in body:
        return "cancellation", "إلغاء قبل التفعيل"
    if "تفعّل" in body or "تفعيل" in body:
        return "activation", "تفعيل التوصية"
    if "أُغلق" in body or "إغلاق" in body:
        return "close", "إغلاق التوصية"
    if "عُدّل" in body or "تعديل" in body or "تصحيح" in body:
        return "edit", "تعديل على التوصية"
    if "تذكير" in body:
        return "reminder", "تذكير"
    return "notice", "تنبيه على توصيتك"


def _declared(text, *labels):
    for label in labels:
        match = re.search(label + r"\s*:?\s*([+-]?[0-9]+(?:\.[0-9]+)?\s*%)", text or "")
        if match:
            return match.group(1).replace(" ", "")
    return None


_ALERT_OPERATIONS = (PublicationDeliveryOperation.FOLLOWER_NOTICE.value,
                     PublicationDeliveryOperation.DELIVERY_ALERT.value,
                     ALERT, ABSENCE_ALERT)


def _alert_scope(actor):
    """The one recipient scope shared by the list and the read stamp:
    the stamp can never reach a row the list would not show."""
    d = PublicationDelivery
    return (d.telegram_channel_id == actor.telegram_user_id,
            d.telegram_channel_id > 0,
            d.operation.in_(_ALERT_OPERATIONS),
            or_(d.last_error.is_(None), d.last_error != _SUPERSEDED))


def read_personal_alert_receipts(session, actor):
    """The caller authenticates the active account; scope is the destination, not authorship."""
    d = PublicationDelivery
    rows = session.execute(
        select(d.id, d.recommendation_id, Recommendation.public_ref, Recommendation.asset,
               Recommendation.side, Recommendation.analyst_id, d.operation, d.status, d.created_at, d.sent_at,
               d.read_at, d.payload_json, d.last_error)
        .outerjoin(Recommendation, Recommendation.id == d.recommendation_id)
        .where(*_alert_scope(actor))
        .order_by(d.created_at.desc(), d.id.desc()).limit(LIMIT)
    ).all()
    # Canonical detail accepts a personal scalar UserTrade, not the source recommendation ref.
    # Resolve only an unambiguous existing detail in the recipient's own scope.
    source_ids = {row.recommendation_id for row in rows if _public_ref(row.public_ref)}
    details = dict(session.execute(
        select(UserTrade.source_recommendation_id, func.min(UserTrade.public_ref))
        .where(UserTrade.user_id == actor.id, UserTrade.is_personal, scalar_user_trade_projection(),
               UserTrade.source_recommendation_id.in_(source_ids))
        .group_by(UserTrade.source_recommendation_id).having(func.count(UserTrade.id) == 1)
    ).all()) if source_ids else {}

    items = []
    for row in rows:
        payload = row.payload_json if isinstance(row.payload_json, dict) else {}
        lines = _plain_lines(payload.get("text"))
        text = "\n".join(lines)
        kind, kind_label = classify_alert(row.operation, payload, text)
        ref = _public_ref(row.public_ref)
        failed = row.status == "FAILED"
        detail_ref = _public_ref(details.get(row.recommendation_id)) if ref else None
        items.append({
            "alert_id": row.id,
            "recommendation_ref": ref,
            "detail_ref": detail_ref,
            # The layer this recipient is authorized for, named by Core:
            # own trade -> trader, owning analyst -> analyst, else the
            # follower layer (still membership-checked at read time).
            "record_layer": (None if ref is None else
                             "trader" if detail_ref else
                             "analyst" if row.analyst_id == actor.id else
                             "follower"),
            "asset": row.asset,
            "side": str(row.side).upper() if row.side else None,
            "kind": kind,
            "alert_type": kind_label,
            "title": lines[0] if lines else kind_label,
            "detail": "\n".join(lines[1:]) or None,
            "share": _declared(text, "الحصة"),
            "remaining": _declared(text, "المتبقي"),
            "result_pct": _declared(text, "النتيجة الكلية", "المحقق على الكلي", "النتيجة"),
            "delivery_state": row.status if row.status in _STATE_LABEL else None,
            "delivery_state_label": _STATE_LABEL.get(row.status),
            "failed": failed,
            "failure_step_ar": _FAILURE_STEP_AR if failed else None,
            "created_at": _utc(row.created_at),
            "sent_at": _utc(row.sent_at),
            "read_at": _utc(row.read_at),
        })
    return {
        "ok": True, "schema_version": SCHEMA_VERSION, "as_of": _utc(datetime.now(timezone.utc)),
        "timezone": "Asia/Aden",
        "timezone_label_ar": "كل الأوقات في تنبيهاتي بتوقيت عدن",
        "coverage": {"scope": "ACCOUNT_PRIVATE_NOTICES", "limit": LIMIT,
                     "order": "CREATED_DESC_STABLE", "read_receipt_available": True},
        "items": items,
    }


def mark_personal_alert_read(session, actor, alert_id):
    """The recipient's own read action: stamps read_at once, in their scope only.

    One atomic compare-and-set UPDATE (``read_at IS NULL`` in the same
    statement, same scope as the list) — never SELECT-then-write, so two
    simultaneous stamps cannot both write or overwrite the first stamp.
    A zero-row update means either already stamped (return that stamp)
    or outside this recipient's scope (None, indistinguishable)."""
    if type(alert_id) is not int or alert_id <= 0:
        return None
    d = PublicationDelivery
    stamped_at = datetime.now(timezone.utc)
    result = session.execute(
        update(d).where(d.id == alert_id, *_alert_scope(actor), d.read_at.is_(None))
        .values(read_at=stamped_at)
        .execution_options(synchronize_session=False))
    if result.rowcount == 1:
        session.flush()
        return {"alert_id": alert_id, "read_at": _utc(stamped_at)}
    existing = session.execute(
        select(d.read_at).where(d.id == alert_id, *_alert_scope(actor))
    ).scalars().first()
    if existing is None:
        return None
    return {"alert_id": alert_id, "read_at": _utc(existing)}
