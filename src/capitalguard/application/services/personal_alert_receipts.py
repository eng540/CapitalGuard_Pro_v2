"""Read-only projection of persisted private-recipient Outbox receipts."""
from datetime import datetime, timezone

from sqlalchemy import func, select

from capitalguard.application.services.channel_post_edit_audit import ABSENCE_ALERT, ALERT
from capitalguard.infrastructure.db.models import PublicationDelivery, Recommendation, UserTrade
from capitalguard.infrastructure.db.models.publication_delivery import PublicationDeliveryOperation
from capitalguard.infrastructure.db.plan_projection import scalar_user_trade_projection

LIMIT = 100
SCHEMA_VERSION = "personal-alert-receipts.1"
_KIND_SOURCE = {
    PublicationDeliveryOperation.FOLLOWER_NOTICE.value: ("تنبيه متابعة", "مراجعة تاريخية لسجل التوصية"),
    PublicationDeliveryOperation.DELIVERY_ALERT.value: ("إنذار تسليم", "حالة تسليم الإشعارات في الصندوق الدائم"),
    ALERT: ("رصد تعديل منشور", "تدقيق منشور التوصية في تيليجرام"),
    ABSENCE_ALERT: ("تعذّر الوصول إلى منشور", "رد تيليجرام عند محاولة الرد على المنشور الأصلي"),
}
_STATE_LABEL = {
    "PENDING": "بانتظار الإرسال",
    "PROCESSING": "قيد المعالجة",
    "SENT": "إرسال مسجّل",
    "RETRY": "إعادة المحاولة مسجّلة",
    "FAILED": "فشل مسجّل",
}


def _utc(value):
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)  # Core DB stores UTC; SQLite returns naive instants.
    return value.astimezone(timezone.utc).isoformat()


def _public_ref(value):
    return value if (isinstance(value, str) and 0 < len(value) <= 40 and value.strip() == value
                     and not any(ord(c) < 32 or ord(c) == 127 for c in value)) else None


def read_personal_alert_receipts(session, actor):
    """The caller authenticates the active account; scope is the destination, not authorship."""
    d = PublicationDelivery
    rows = session.execute(
        select(d.recommendation_id, Recommendation.public_ref, d.operation, d.status, d.created_at, d.sent_at)
        .outerjoin(Recommendation, Recommendation.id == d.recommendation_id)
        .where(d.telegram_channel_id == actor.telegram_user_id, d.telegram_channel_id > 0,
               d.operation.in_(_KIND_SOURCE))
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
        kind, source = _KIND_SOURCE[row.operation]
        ref = _public_ref(row.public_ref)
        items.append({
            "recommendation_ref": ref,
            "detail_ref": _public_ref(details.get(row.recommendation_id)) if ref else None,
            "alert_type": kind,
            "source": source,
            "delivery_state": row.status if row.status in _STATE_LABEL else None,
            "delivery_state_label": _STATE_LABEL.get(row.status),
            "created_at": _utc(row.created_at),
            "sent_at": _utc(row.sent_at),
            "read_at": None,  # No recipient read receipt exists; never inferred from send or access.
        })
    return {
        "ok": True, "schema_version": SCHEMA_VERSION, "as_of": _utc(datetime.now(timezone.utc)),
        "coverage": {"scope": "ACCOUNT_PRIVATE_OUTBOX", "limit": LIMIT,
                     "order": "CREATED_DESC_STABLE", "read_receipt_available": False},
        "items": items,
    }
