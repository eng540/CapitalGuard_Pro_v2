"""Outputs E: one layered read of a single recommendation record.

One Core read, four layers checked here (in the read response) and again
in the Web UI — never a hidden button alone. There is no anonymous or
link-holder access: every layer needs the matched active Telegram
identity, and the follower layer additionally needs the same proof the
working bot destination requires — the owning analyst, an admin, or a
verified member of a channel where this exact recommendation was
actually published (SENT card matching the published post). A private
channel's record, including texts of notices deleted from it, never
leaves that channel's scope:

- ``follower``: owner/admin or verified member of a publication channel.
  Events, prices, shares, results with their basis and the costs phrase,
  before/after edits and corrections, and the texts of channel notices
  deleted from a channel inside the caller's authorized scope. This is
  not the deferred public record and carries no methodology, proof,
  audit or comparison surface.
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
being hidden from a user face. Owner-only system events (feed/evidence
gaps, degradation, recovery — 2026-12-30 08:04) are filtered out of
every non-owner layer server-side; only the admin (owner) sees them.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from types import SimpleNamespace

from sqlalchemy import and_, select

from capitalguard.application.display_presentation import (
    arabic_event_label, arabic_mode_label, face_status_label,
    is_owner_only_event, is_plan_event, plan_event_clock,
)
from capitalguard.domain.entry_plan import EntryPlan
from capitalguard.domain.financial_metrics import effective_entry
from capitalguard.domain.result_contract import COSTS_LABEL_AR
from capitalguard.domain.value_objects import stored_open_after_shares
from capitalguard.infrastructure.db.models import (
    Channel, PublicationDelivery, PublishedMessage, Recommendation,
    RecommendationEvent, User, UserTrade,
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
# One neutral refusal for unknown, unpublished, shadow, unauthorized and
# wrong-layer alike: the response never distinguishes existence.
REFUSAL_AR = "هذا السجل غير متاح لهذا الحساب أو رابطه غير صحيح. افتحه من حسابك الموثق في تيليجرام، أو من زر «سجل التوصية» في قناته إن كنت عضواً فيها."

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
    # Exact written share: a positive remainder under 0.1% (0.05%) is
    # declared as written, never rounded to 0% or hidden.
    number = _num(value)
    return None if number is None else format(Decimal(number).normalize(), "f") + "%"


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


def _entry_plan_view(row, *, require_plan_kind):
    """Planned entry terms for the record face (D36).

    The scalar ``entry`` of a weighted plan is only its first level, so
    presenting it alone misstates the plan the signed preview and the
    channel card show. This view carries every written leg with its
    share plus the same completion average the card derives
    (``sum(price * share) / planned_share``); a zone carries both edges
    and no average, and a single entry returns ``None`` so the existing
    single-entry face is unchanged. Terms that exist but cannot be read
    as the stored plan are declared unavailable, never silently reduced
    to the first level. Unstated weights stay unstated: no average is
    invented for them, and a planned total below 100% declares its
    unfunded remainder instead of normalizing."""
    terms = getattr(row, "entry_plan_terms", None)
    kind = getattr(row, "native_order_kind", None)
    if terms is None and kind != "PLAN":
        return None
    unavailable = {"kind": "unavailable",
                   "label_ar": "تفاصيل خطة الدخول غير متاحة",
                   "legs": [], "average_entry": None,
                   "planned_share": None, "unfunded_share": None}
    if require_plan_kind and kind != "PLAN":
        return unavailable
    if not isinstance(terms, dict):
        return unavailable
    try:
        plan = EntryPlan.from_terms(
            terms["legs"], terms.get("close_interval_ms"),
            terms.get("close_inclusive", True))
    except (ArithmeticError, KeyError, TypeError, ValueError):
        return unavailable
    if not plan.is_weighted and not plan.is_zone:
        return None
    planned = plan.planned_share
    average = None
    if plan.is_weighted and plan.weights_stated and planned:
        average = _num(sum((leg.price * leg.share for leg in plan.legs),
                           Decimal(0)) / planned)
    return {
        "kind": "weighted" if plan.is_weighted else "zone",
        "label_ar": ("خطة دخول موزونة · Weighted" if plan.is_weighted
                     else "منطقة الدخول · Zone"),
        "legs": [{"n": index,
                  "label": f"Entry {index}" if plan.is_weighted else "Entry",
                  "price": _num(leg.price),
                  "price_to": _num(leg.price_to),
                  "share": _share(leg.share) if leg.share is not None else None}
                 for index, leg in enumerate(plan.legs, 1)],
        "average_entry": average,
        "planned_share": _share(planned) if planned is not None else None,
        "unfunded_share": (_share(Decimal(100) - planned)
                           if planned is not None and planned < 100 else None),
    }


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
    # Event time vs save time, named separately (item 18): ``at`` stays
    # the recorded (persistence) instant for compatibility; a proven
    # ordered-plan venue instant is ``event_at`` with its basis, and a
    # plan event without one declares the event time unproven.
    clock = plan_event_clock(data)
    view = {
        "label_ar": arabic_event_label(event.event_type),
        "mode_label_ar": arabic_mode_label(data.get("mode")) if data.get("mode") else None,
        "at": _utc(event.event_timestamp),
        "recorded_at": _utc(event.event_timestamp),
        "event_at": clock["utc"] if clock else None,
        "event_time_basis_ar": (clock["basis_ar"] if clock else
                                "وقت الحدث غير مثبت" if is_plan_event(data) else None),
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


def publication_channels(session, rec_id):
    """Channels where this exact recommendation was actually published:
    a SENT CREATE/REPLACE card matching the published post (channel and
    message). A catalog row, a queued/failed delivery, or the
    recommendation's own channel_id alone proves no publication."""
    delivery, post = PublicationDelivery, PublishedMessage
    rows = session.execute(
        select(delivery.telegram_channel_id).distinct()
        .join(post, and_(post.recommendation_id == delivery.recommendation_id,
                         post.telegram_channel_id == delivery.telegram_channel_id,
                         post.telegram_message_id == delivery.telegram_message_id))
        .where(delivery.recommendation_id == rec_id,
               delivery.operation.in_(("CREATE", "REPLACE")),
               delivery.status == "SENT",
               delivery.telegram_channel_id < 0,
               delivery.telegram_message_id > 0)
    ).scalars().all()
    return frozenset(rows)


def record_access_plan(session, public_ref, actor, *, is_admin=False, layer="follower"):
    """Plan a record read without holding a session over Telegram I/O.

    Returns the publication channels whose membership still needs fresh
    verification for this caller (empty for owner/admin, unknown and
    shadow references alike — the caller cannot tell them apart). Only
    the follower layer is membership-gated: the trader layer is
    authorized independently by owning the trade, the analyst layer by
    owning the recommendation and the admin layer by identity, so an
    unprovable Telegram membership must never block them."""
    if layer != "follower":
        return frozenset()
    if actor is None or not isinstance(public_ref, str) or not (0 < len(public_ref) <= 40):
        return frozenset()
    rec = session.execute(
        select(Recommendation).where(Recommendation.public_ref == public_ref)
    ).scalars().first()
    if rec is None or rec.is_shadow or is_admin or actor.id == rec.analyst_id:
        return frozenset()
    return publication_channels(session, rec.id)


def _final_target_note(rec, events=()):
    """Promise matches behaviour, two contracts kept distinct: written
    shares totalling below 100 leave the declared remainder open after
    the final target; an unstated share is the separate D contract whose
    remainder closes at the final target.

    The promised amount is derived from the stored result — the row's
    stored open size minus the still-unhit written shares, quantized at
    every step as the writers store it — never from the written
    remainder alone. A legacy 99.999% share therefore withdraws its
    0.001% promise (the stored remainder is 0% and the row closes),
    while a stored 0.01% remainder is promised as 0.01%. An ACTIVE row
    already storing 0.00 with its final target recorded promises
    nothing open."""
    status = getattr(rec.status, "value", rec.status)
    if status == "CLOSED" or not rec.targets:
        return None
    shares = []
    for target in rec.targets if isinstance(rec.targets, list) else []:
        raw = target.get("close_percent", target.get("percentage", target.get("share"))) \
            if isinstance(target, dict) else None
        try:
            shares.append(Decimal(str(raw)))
        except (InvalidOperation, ValueError, TypeError):
            return "حصة هدف غير مذكورة: تُغلق البقية عند بلوغ الهدف الأخير."
    if shares and all(0 <= share <= 100 for share in shares):
        remainder = Decimal(100) - sum(shares)
        if remainder == 0:
            return "حصص الأهداف مجموعها 100%؛ عند بلوغ الهدف الأخير لا يبقى مركز مفتوح."
        if remainder > 0:
            hit = {getattr(event, "event_type", None) for event in events or ()}
            unhit = [share for index, share in enumerate(shares, 1)
                     if f"TP{index}_HIT" not in hit]
            stored = stored_open_after_shares(
                getattr(rec, "open_size_percent", None), unhit)
            if stored is None:
                return (f"حصص الأهداف مجموعها {_share(sum(shares))}؛ "
                        "لا وعد ببقية مفتوحة بعد الأهداف.")
            if stored == 0:
                if f"TP{len(shares)}_HIT" in hit:
                    return (f"حصص الأهداف مجموعها {_share(sum(shares))}؛ الباقي المعلن "
                            f"{_share(remainder)} لا يبقى مفتوحاً، إذ الحجم المحفوظ الآن 0%.")
                return (f"حصص الأهداف مجموعها {_share(sum(shares))}؛ الباقي المعلن "
                        f"{_share(remainder)} لا يبقى مفتوحاً بعد الهدف الأخير، إذ الحجم "
                        "المحفوظ عندها 0% بدقة الحفظ 0.01%، فتُغلق التوصية عند بلوغه.")
            if stored == remainder:
                return (f"حصص الأهداف مجموعها {_share(sum(shares))}؛ الباقي المعلن "
                        f"{_share(remainder)} يبقى مفتوحاً بعد الأهداف، "
                        "يخضع لوقف الخسارة أو إغلاق المحلل.")
            return (f"حصص الأهداف مجموعها {_share(sum(shares))}؛ الباقي المحفوظ "
                    f"{_share(stored)} يبقى مفتوحاً بعد الأهداف، "
                    "يخضع لوقف الخسارة أو إغلاق المحلل.")
    return None


def _deleted_channel_notices(session, rec_id, channel_ids):
    """Texts of channel event notices (the live-event replies that a newer
    event deleted from the channel) — kept in the record, never lost, and
    only from channels inside the caller's authorized scope."""
    if not channel_ids:
        return []
    rows = session.execute(
        select(PublicationDelivery)
        .where(PublicationDelivery.recommendation_id == rec_id,
               PublicationDelivery.telegram_channel_id.in_(sorted(channel_ids)),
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


def _notes(rec):
    """Named analyst notes, full text (item 25).

    Stored on the recommendation and shown in preview; the record is
    where long notes were promised to appear. Only the technical
    ``Lev:`` fragment is stripped, as on the cards; the analyst's own
    words are never truncated here.
    """
    notes = getattr(rec, "notes", None)
    if not isinstance(notes, str):
        return None
    clean = re.sub(r"Lev:?\s*\d+x?\s*\|?", "", notes, flags=re.IGNORECASE).strip()
    return clean or None


def _follower_layer(session, rec, events, scope_channels, display_events=None):
    status_label, partial = _status_face(rec, events)
    status = getattr(rec.status, "value", rec.status)
    result = _closed_result(rec, events) if status == "CLOSED" else partial
    # Name only a channel inside the caller's scope, never another
    # channel this recommendation was cross-posted to.
    channel = session.execute(
        select(Channel).where(Channel.telegram_channel_id.in_(sorted(scope_channels)))
        .order_by(Channel.id).limit(1)
    ).scalars().first() if scope_channels else None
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
        "entry_plan": _entry_plan_view(rec, require_plan_kind=True),
        "stop_loss": _num(rec.stop_loss),
        "targets": _targets(rec.targets),
        "final_target_note_ar": _final_target_note(rec, events),
        "notes": _notes(rec),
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
        "events": [_event_view(event) for event in
                   (events if display_events is None else display_events)],
        "deleted_channel_notices": _deleted_channel_notices(session, rec.id, scope_channels),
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
        # A tracked copy of a plan carries the same written terms; its
        # record shows the whole plan, not only the first level.
        "entry_plan": _entry_plan_view(trade, require_plan_kind=False),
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
        "notes": _notes(rec),
        "correction_tools_ar": "التصحيح الموثق من البوت: عدّل القيمة فيُسجَّل قبل/بعد ويصل المتابعين، ولا يُمحى الأصل من السجل.",
        # Item 25: management actions live in the bot today; the Web
        # record names that path instead of pretending to own tools it
        # does not have. Web mutations need a Core command API batch.
        "management_tools_ar": "أدوات الإغلاق والإلغاء والتعديل والوقف المتحرك في البوت حالياً، من بطاقة التوصية في «المفعّلة»؛ صفحة السجل للقراءة والتوثيق.",
        "costs_label_ar": COSTS_LABEL_AR,
    }


def _admin_layer(session, rec, events):
    deliveries = session.execute(
        select(PublicationDelivery)
        .where(PublicationDelivery.recommendation_id == rec.id)
        .order_by(PublicationDelivery.id).limit(200)
    ).scalars().all()
    return {
        # Same safe event view as every layer: no raw event payload or
        # internal keys on a user face, admin included.
        "notes": _notes(rec),
        "events": [_event_view(e) for e in events],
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
                               actor=None, is_admin=False,
                               authorized_channels=frozenset()):
    """One layered read for a matched active ``actor``.

    ``authorized_channels`` are publication channels whose membership was
    freshly verified for this actor (see ``record_access_plan``); they are
    intersected with the actual publication channels here, so a stale or
    foreign channel grant opens nothing. Returns None for unknown,
    shadow, unpublished-to-this-caller and unauthorized references alike
    (neutral: existence is never distinguished), and raises
    RecordLayerRefused with the same neutral message for a layer the
    caller does not own — with no data from any layer attached.
    """
    if layer not in LAYERS or actor is None:
        raise RecordLayerRefused(str(layer))
    if not isinstance(public_ref, str) or not (0 < len(public_ref) <= 40):
        return None
    rec = session.execute(
        select(Recommendation).where(Recommendation.public_ref == public_ref)
    ).scalars().first()
    if rec is None or rec.is_shadow:
        return None
    published = publication_channels(session, rec.id)
    member_channels = frozenset(authorized_channels or ()) & published
    is_owner = actor.id == rec.analyst_id
    # Owner/admin scope is every actual publication channel; a member's
    # scope is only the channel(s) they were verified in.
    scope_channels = published if (is_owner or is_admin) else member_channels
    own_trade = _own_trade(session, actor.id, rec.id)
    available = []
    if is_owner or is_admin or member_channels:
        available.append("follower")
    if own_trade is not None:
        available.append("trader")
    if is_owner:
        available.append("analyst")
    if is_admin:
        available.append("admin")
    if layer not in available:
        raise RecordLayerRefused(layer)
    events = session.execute(
        select(RecommendationEvent)
        .where(RecommendationEvent.recommendation_id == rec.id)
        .order_by(RecommendationEvent.event_timestamp, RecommendationEvent.id)
    ).scalars().all()

    # Owner-only system events (2026-12-30 08:04) never reach a
    # follower, trader or analyst feed; only the owner (admin) sees
    # them, in the follower and admin layers alike. The durable rows
    # stay for owner/audit and still feed result derivations above.
    visible_events = events if is_admin else [
        event for event in events if not is_owner_only_event(event.event_type)]
    body = {
        "follower": lambda: _follower_layer(
            session, rec, events, scope_channels, display_events=visible_events),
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
