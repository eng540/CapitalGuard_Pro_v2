"""Outputs E: one layered read of a single recommendation record.

The channel card's «سجل التوصية» destination. One Core read, four layers
checked here (in the read response) and again in the Web UI — never a
hidden button alone:

- ``follower``: the link holder / follower layer. Events, prices, shares,
  results with their basis and the costs phrase, before/after edits and
  corrections, and the texts of channel notices that were deleted from
  the channel. This is the channel-public record of one recommendation;
  it is not the deferred public record and carries no methodology,
  proof, audit or comparison surface.
- ``trader``: only the matched trader's own trade (their remaining size
  and result), never another person's.
- ``analyst``: only the owning analyst — delivery state of their
  channels, their alarms and their documented-correction tools. Never
  followers' trades or their aggregate. If the analyst also tracked
  their own recommendation as a trader, their own trade is theirs alone.
- ``admin``: the whole internal record (management only).

Requesting a layer the caller does not own is an Arabic refusal with no
data from any other layer. Times in this record are Asia/Aden, declared
once by the surface (``timezone`` below); the channel card face stays
UTC by the owner's 2026-12-23 decision. Nothing internal is deleted by
being hidden from a user face.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from types import SimpleNamespace

from sqlalchemy import select

from capitalguard.application.display_presentation import arabic_event_label, face_status_label
from capitalguard.domain.financial_metrics import effective_entry
from capitalguard.domain.result_contract import COSTS_LABEL_AR
from capitalguard.infrastructure.db.models import (
    Channel, PublicationDelivery, Recommendation, RecommendationEvent, User, UserTrade,
)
from capitalguard.infrastructure.db.plan_projection import scalar_user_trade_projection

SCHEMA_VERSION = "recommendation-record.1"
RECORD_TIMEZONE = "Asia/Aden"
LAYERS = ("follower", "trader", "analyst", "admin")
LAYER_LABELS_AR = {
    "follower": "سجل التوصية",
    "trader": "صفقتي",
    "analyst": "توصيتي وقنواتي",
    "admin": "السجل الكامل للإدارة",
}
REFUSAL_AR = "هذه الطبقة من السجل ليست لحسابك. يمكنك فتح طبقة سجل التوصية العامة لحامل الرابط، أو طبقتك الخاصة إن كنت صاحبها."

# Event types whose before/after values belong in the follower record.
_EDIT_EVENT_TYPES = {
    "SL_UPDATED", "TP_UPDATED", "TARGETS_UPDATED", "ENTRY_UPDATED",
    "SOURCE_SL_UPDATED", "SOURCE_TARGETS_UPDATED", "CORRECTION",
    "CORRECTED", "MANUAL_CORRECTION", "DATA_CORRECTED",
}
# Internal-only event payload keys never leave Core in a user layer.
_SAFE_EVENT_KEYS = (
    "price", "lifecycle_close_percent", "close_percent", "observed_return_pct",
    "reason", "mode", "old_stop_loss", "new_stop_loss", "stop_loss",
    "old_entry", "new_entry", "entry", "old_targets", "new_targets", "targets",
    "field", "before", "after", "old_value", "new_value",
)


class RecordLayerRefused(Exception):
    """Arabic refusal for a layer the caller does not own; carries no data."""

    def __init__(self, layer: str):
        super().__init__(REFUSAL_AR)
        self.layer = layer
        self.message_ar = REFUSAL_AR


def _utc(value):
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def _num(value):
    if value is None:
        return None
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return format(number.normalize(), "f") if number == number.to_integral() else format(number, "f")


def _pct(value):
    number = _num(value)
    return None if number is None else f"{Decimal(number):+.2f}%"


def _share(value):
    number = _num(value)
    return None if number is None else f"{Decimal(number):.2f}".rstrip("0").rstrip(".") + "%"


def _targets(raw):
    items = []
    if isinstance(raw, list):
        for index, target in enumerate(raw, 1):
            if isinstance(target, dict):
                price = target.get("price", target.get("value"))
                share = target.get("close_percent", target.get("percentage", target.get("share")))
            else:
                price, share = target, None
            items.append({"n": index, "label": f"TP{index}", "price": _num(price),
                          "share": _share(share) if share not in (None, 0, "0") else None})
    return items


def _status_face(rec, events):
    status = getattr(rec.status, "value", rec.status)
    remaining = Decimal(str(rec.open_size_percent)) if rec.open_size_percent is not None else None
    if status == "ACTIVE" and remaining is not None and remaining < 100:
        realized = _realized_on_total(rec, events)
        closed = Decimal(100) - remaining
        label = f"Active · {_share(closed)} Realized"
        return label, realized
    return face_status_label(status) or "Active", None


def _realized_on_total(rec, events):
    from capitalguard.application.services.position_returns import active_partial_realized

    record = SimpleNamespace(entry=effective_entry(rec), entry_activation_price=None,
                             side=rec.side, open_size_percent=rec.open_size_percent,
                             events=events)
    try:
        realized = active_partial_realized(record)
    except Exception:
        return None
    if not realized:
        return None
    return {"value_pct": _pct(realized.get("realized_on_total_pct")),
            "basis_ar": "المحقق على الكلي من أسعار الخروج بحسب حصة كل جزء مغلق",
            "remaining": _share(rec.open_size_percent),
            "costs_label_ar": COSTS_LABEL_AR}


def _closed_result(rec, events):
    from capitalguard.application.services.result_card_service import (
        recommendation_recorded_result, stored_result_card_model,
    )

    record = SimpleNamespace(entry=effective_entry(rec), side=rec.side,
                             exit_price=rec.exit_price, events=events,
                             native_order_kind=getattr(rec, "native_order_kind", None),
                             native_acceptance_revision=getattr(rec, "native_acceptance_revision", None),
                             pnl_percentage=getattr(rec, "pnl_percentage", None),
                             pnl_basis=getattr(rec, "pnl_basis", None))
    try:
        outcome = recommendation_recorded_result(record)
        # Same derivation the channel close notice uses: a plain stored
        # close derives in Core from entry/exit; administrative and
        # incomplete-exit records never derive.
        model = stored_result_card_model(
            pnl_percentage=outcome["value"], pnl_basis=outcome["basis"],
            exit_price=rec.exit_price, close_reason=None, market=rec.market,
            entry=record.entry if outcome["derive_allowed"] else None,
            side=rec.side if outcome["derive_allowed"] else None)
        value = model["value"] if model["availability"] == "MEASURED" else None
    except Exception:
        value = None
    if value is None:
        return {"value_pct": None, "basis_ar": "النتيجة غير مثبتة من أحداث مكتملة؛ لا رقم مخترع",
                "remaining": _share(rec.open_size_percent), "costs_label_ar": COSTS_LABEL_AR}
    return {"value_pct": _pct(value),
            "basis_ar": "النتيجة الكلية من أسعار الخروج بحسب حصة كل جزء مغلق",
            "remaining": _share(rec.open_size_percent), "costs_label_ar": COSTS_LABEL_AR}


def _event_view(event):
    data = event.event_data if isinstance(event.event_data, dict) else {}
    view = {
        "label_ar": arabic_event_label(event.event_type),
        "at": _utc(event.event_timestamp),
        "price": _num(data.get("price")),
        "share": _share(data.get("lifecycle_close_percent", data.get("close_percent"))),
        "return_pct": _pct(data.get("observed_return_pct")),
        "is_edit": event.event_type in _EDIT_EVENT_TYPES,
    }
    if view["is_edit"]:
        view["before_after"] = _before_after(event.event_type, data)
    return view


def _before_after(event_type, data):
    pairs = []
    def add(label, before, after):
        if before is not None or after is not None:
            pairs.append({"field_ar": label, "before": _num(before) if not isinstance(before, list) else before,
                          "after": _num(after) if not isinstance(after, list) else after})
    add("Stop Loss", data.get("old_stop_loss"), data.get("new_stop_loss", data.get("stop_loss")))
    add("Entry", data.get("old_entry"), data.get("new_entry", data.get("entry")))
    if data.get("old_targets") is not None or data.get("new_targets") is not None:
        pairs.append({"field_ar": "Targets",
                      "before": _targets(data.get("old_targets")),
                      "after": _targets(data.get("new_targets", data.get("targets")))})
    if not pairs and (data.get("before") is not None or data.get("after") is not None):
        pairs.append({"field_ar": str(data.get("field") or "القيمة"),
                      "before": _num(data.get("before")), "after": _num(data.get("after"))})
    return pairs


_TAG = re.compile(r"<[^>]+>")


def _plain(text):
    return _TAG.sub("", str(text or "")).strip()


def _deleted_channel_notices(session, rec_id):
    """Texts of channel event notices (the live-event replies that a newer
    event deleted from the channel) — kept in the record, never lost."""
    rows = session.execute(
        select(PublicationDelivery)
        .where(PublicationDelivery.recommendation_id == rec_id,
               PublicationDelivery.telegram_channel_id < 0,
               PublicationDelivery.operation.in_(("REPLY", "CLOSE")),
               PublicationDelivery.status == "SENT")
        .order_by(PublicationDelivery.created_at, PublicationDelivery.id)
    ).scalars().all()
    notices = []
    for row in rows:
        payload = row.payload_json if isinstance(row.payload_json, dict) else {}
        text = _plain(payload.get("text"))
        if text:
            notices.append({"text": text, "at": _utc(row.sent_at or row.created_at)})
    return notices


def _follower_layer(session, rec, events):
    status_label, partial = _status_face(rec, events)
    status = getattr(rec.status, "value", rec.status)
    result = _closed_result(rec, events) if status == "CLOSED" else partial
    channel = session.get(Channel, rec.channel_id) if rec.channel_id else None
    analyst = session.get(User, rec.analyst_id)
    profile_name = None
    if analyst is not None and getattr(analyst, "analyst_profile", None) is not None:
        profile_name = analyst.analyst_profile.public_name
    margin = None
    if rec.leverage_x and status == "PENDING":
        # Owner decision 18:42: theoretical margin risk lives in the
        # pending record (and private face), never on the channel face.
        entry, stop = Decimal(str(rec.entry)), Decimal(str(rec.stop_loss))
        if entry > 0:
            distance = abs(entry - stop) / entry * Decimal(100)
            margin = {"label": "Margin risk at Stop (theoretical)",
                      "value_pct": _pct(distance * Decimal(rec.leverage_x))}
    return {
        "asset": rec.asset,
        "side": str(rec.side).upper(),
        "market": "Spot" if str(rec.market or "").lower() == "spot" else "Futures",
        "leverage": f"{rec.leverage_x}x" if rec.leverage_x else None,
        "status_label": status_label,
        "order_type": getattr(rec.order_type, "value", rec.order_type),
        "entry": _num(effective_entry(rec)),
        "stop_loss": _num(rec.stop_loss),
        "targets": _targets(rec.targets),
        "remaining": _share(rec.open_size_percent),
        "result": result,
        "margin_risk": margin,
        "analyst_name": profile_name,
        "channel_title": channel.title if channel else None,
        "channel_username": channel.username if channel else None,
        "published_at": _utc(rec.created_at),
        "activated_at": _utc(rec.activated_at),
        "closed_at": _utc(rec.closed_at),
        "exit_price": _num(rec.exit_price),
        "events": [_event_view(event) for event in events],
        "deleted_channel_notices": _deleted_channel_notices(session, rec.id),
        "costs_label_ar": COSTS_LABEL_AR,
    }


def _own_trade(session, user_id, rec_id):
    if user_id is None:
        return None
    return session.execute(
        select(UserTrade).where(UserTrade.user_id == user_id,
                                UserTrade.source_recommendation_id == rec_id,
                                UserTrade.is_personal, scalar_user_trade_projection())
        .order_by(UserTrade.created_at.desc(), UserTrade.id.desc()).limit(1)
    ).scalars().first()


def _trader_layer(trade):
    return {
        "asset": trade.asset,
        "side": str(trade.side).upper(),
        "status_label": face_status_label(
            {"ACTIVATED": "ACTIVE", "PENDING_ACTIVATION": "PENDING",
             "WATCHLIST": "PENDING"}.get(getattr(trade.status, "value", trade.status),
                                         getattr(trade.status, "value", trade.status))) or "Active",
        "entry": _num(trade.entry),
        "stop_loss": _num(trade.stop_loss),
        "targets": _targets(trade.targets),
        "remaining": _share(trade.open_size_percent),
        "result": ({"value_pct": _pct(trade.pnl_percentage),
                    "basis_ar": "نتيجة صفقتك من أسعار الخروج بحسب حصة كل جزء مغلق",
                    "remaining": _share(trade.open_size_percent),
                    "costs_label_ar": COSTS_LABEL_AR}
                   if trade.pnl_percentage is not None else None),
        "costs_label_ar": COSTS_LABEL_AR,
    }


_DELIVERY_LABEL_AR = {
    "PENDING": "بانتظار الإرسال", "PROCESSING": "قيد الإرسال",
    "SENT": "أُرسلت إلى القناة", "RETRY": "إعادة إرسال مجدولة",
    "FAILED": "فشل الإرسال — راجع الحالة ثم أعد من مسار الحالة",
}


def _analyst_layer(session, rec, analyst):
    rows = session.execute(
        select(PublicationDelivery)
        .where(PublicationDelivery.recommendation_id == rec.id,
               PublicationDelivery.telegram_channel_id < 0,
               PublicationDelivery.operation.in_(("CREATE", "REPLACE")))
        .order_by(PublicationDelivery.id)
    ).scalars().all()
    channels = []
    for row in rows:
        channel = session.execute(
            select(Channel).where(Channel.telegram_channel_id == row.telegram_channel_id)
        ).scalars().first()
        channels.append({
            "channel_title": (channel.title if channel else None) or "قناتك",
            "delivery_label_ar": _DELIVERY_LABEL_AR.get(row.status, "حالة التسليم قيد المتابعة"),
            "sent_at": _utc(row.sent_at),
            "failed": row.status == "FAILED",
        })
    alarms = session.execute(
        select(PublicationDelivery)
        .where(PublicationDelivery.recommendation_id == rec.id,
               PublicationDelivery.operation == "DELIVERY_ALERT",
               # Only alarms addressed to this analyst — never another
               # recipient's (admin/follower) alarm text.
               PublicationDelivery.telegram_channel_id == analyst.telegram_user_id)
        .order_by(PublicationDelivery.created_at.desc(), PublicationDelivery.id.desc()).limit(20)
    ).scalars().all()
    return {
        "channels": channels,
        "alarms": [{"text": _plain((row.payload_json or {}).get("text")),
                    "at": _utc(row.created_at)} for row in alarms
                   if _plain((row.payload_json or {}).get("text"))],
        "correction_tools_ar": "التصحيح الموثق من البوت: عدّل القيمة فيُسجَّل قبل/بعد ويصل المتابعين، ولا يُمحى الأصل من السجل.",
        "costs_label_ar": COSTS_LABEL_AR,
    }


def _admin_layer(session, rec, events):
    deliveries = session.execute(
        select(PublicationDelivery)
        .where(PublicationDelivery.recommendation_id == rec.id)
        .order_by(PublicationDelivery.id).limit(200)
    ).scalars().all()
    return {
        "events": [{"label_ar": arabic_event_label(e.event_type), "at": _utc(e.event_timestamp),
                    "data": e.event_data if isinstance(e.event_data, dict) else {}}
                   for e in events],
        "deliveries": [{
            "operation_label_ar": {"CREATE": "نشر البطاقة", "UPDATE": "تحديث البطاقة",
                                   "REPLY": "إشعار حدث", "CLOSE": "إشعار إغلاق",
                                   "FOLLOWER_NOTICE": "تنبيه خاص", "REPLACE": "بطاقة بديلة",
                                   "DELIVERY_ALERT": "إنذار تسليم"}.get(d.operation, "تسليم مسجّل"),
            "delivery_label_ar": _DELIVERY_LABEL_AR.get(d.status, "قيد المتابعة"),
            "attempts": d.attempts, "created_at": _utc(d.created_at),
            "sent_at": _utc(d.sent_at),
            "text": _plain((d.payload_json or {}).get("text")) or None,
        } for d in deliveries],
        "costs_label_ar": COSTS_LABEL_AR,
    }


def read_recommendation_record(session, public_ref, *, layer="follower",
                               actor=None, is_admin=False):
    """One layered read. ``actor`` is the matched User or None (link holder).

    Returns None for an unknown reference (neutral: existence of other
    records is never revealed). Raises RecordLayerRefused for a layer
    the caller does not own — with no data from any layer attached.
    """
    if layer not in LAYERS:
        raise RecordLayerRefused(str(layer))
    if not isinstance(public_ref, str) or not (0 < len(public_ref) <= 40):
        return None
    rec = session.execute(
        select(Recommendation).where(Recommendation.public_ref == public_ref)
    ).scalars().first()
    if rec is None or rec.is_shadow:
        return None
    events = session.execute(
        select(RecommendationEvent)
        .where(RecommendationEvent.recommendation_id == rec.id)
        .order_by(RecommendationEvent.event_timestamp, RecommendationEvent.id)
    ).scalars().all()

    own_trade = _own_trade(session, actor.id if actor else None, rec.id)
    available = ["follower"]
    if own_trade is not None:
        available.append("trader")
    if actor is not None and actor.id == rec.analyst_id:
        available.append("analyst")
    if is_admin:
        available.append("admin")
    if layer not in available:
        raise RecordLayerRefused(layer)

    body = {
        "follower": lambda: _follower_layer(session, rec, events),
        "trader": lambda: _trader_layer(own_trade),
        "analyst": lambda: _analyst_layer(session, rec, actor),
        "admin": lambda: _admin_layer(session, rec, events),
    }[layer]()
    return {
        "ok": True,
        "schema_version": SCHEMA_VERSION,
        "timezone": RECORD_TIMEZONE,
        "timezone_label_ar": "كل الأوقات في هذا السجل بتوقيت عدن",
        "layer": layer,
        "layer_label_ar": LAYER_LABELS_AR[layer],
        "layers_available": [{"id": item, "label_ar": LAYER_LABELS_AR[item]}
                             for item in available],
        "record": body,
        "as_of": _utc(datetime.now(timezone.utc)),
    }
