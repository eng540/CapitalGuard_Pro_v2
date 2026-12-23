"""Owner operations face (outputs package G).

One Arabic operational alarm model over the existing durable outbox:
- متراكم (accumulated): a projection failure past its path bound — card
  edit 10 minutes, publish 2 minutes, PROCESSING untouched 600 seconds —
  or attempts exhausted.
- عالق (stuck): the oldest queued item past its path bound with no
  recorded progress; respecting Retry-After inside the bound is not stuck.
Plus price-stream outage, stall-guard, tamper, absence and exhaustion
alarms.  First alarm immediate; repeats of the same kind inside one hour
are grouped into one summary after the hour.  No fingerprint, no raw
English field, no internal identifier ever reaches the owner chat.
The record itself is never deleted: grouping only counts repeats.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Mapping, Optional

EDIT_BOUND_SECONDS = 600.0        # card edit completion bound
PUBLISH_BOUND_SECONDS = 120.0     # publish stuck bound
PROCESSING_BOUND_SECONDS = 600.0  # PROCESSING untouched bound
GROUP_WINDOW_SECONDS = 3600.0     # repeats grouped for one hour after first
PRICE_STREAM_BOUND_SECONDS = 120.0
GUARD_BOUND_SECONDS = 120.0
SUMMARY_INTERVAL_SECONDS = 86400.0

ATTEMPT_LIMITS = {"CREATE": 5, "UPDATE": 8, "REPLY": 5, "CLOSE": 5,
                  "FOLLOWER_NOTICE": 5, "REPLACE": 5, "DELIVERY_ALERT": 5}
_PUBLISH_OPS = {"CREATE", "REPLY", "CLOSE", "REPLACE", "FOLLOWER_NOTICE", "DELIVERY_ALERT"}
_SUPERSEDED = {"SUPERSEDED", "EDIT_BOUND_REPLACED"}

_KIND_AR = {
    "accumulated": "إسقاط متراكم تجاوز حد مساره",
    "stuck": "عنصر عالق في أول الطابور",
    "exhausted": "استنفاد محاولات التسليم",
    "price_stream": "تعطل بث السعر",
    "stall_guard": "حارس التوقف رصد صمتاً",
    "tamper": "عبث ببطاقة قناة",
    "absence": "غياب منشور مسجل",
}
_IMPACT_AR = {
    "accumulated": "بطاقة أو إشعار لم يصل وجهته داخل حده؛ السجل والبطاقة الأحدث هما الحاضر، والتسليم وحده متأخر.",
    "stuck": "أقدم عنصر في الطابور لم يتقدم، فقد تتأخر العناصر خلفه في المسار نفسه؛ بقية القنوات لا تُحجب به.",
    "exhausted": "تسليم لم يصل بعد كل محاولاته؛ لا يُعاد تلقائياً حتى لا يتكرر، والسجل محفوظ كاملاً.",
    "price_stream": "لا أسعار حية جديدة تصل محرك المتابعة؛ الأحداث السعرية قد تتأخر حتى يعود البث، ولا يُخترع سعر.",
    "stall_guard": "حلقة المتابعة لم تُجب في حدها؛ قد تتأخر التنبيهات حتى تعود، والسجل الدائم لا يضيع.",
    "tamper": "بطاقة قناة عُدّلت أو حُذفت خارج النظام؛ أُعيد رسمها من السجل والحادث مسجل بسياقه.",
    "absence": "منشور مسجل تعذّر الوصول إليه عند الرد؛ لا يثبت ذلك حذفاً، ونُشرت بطاقة بديلة مرتبطة بالسجل.",
}
_ACTION_AR = {
    "accumulated": "راجع حالة إسقاط القناة من لوحة الإدارة؛ إن بقي متجاوزاً أعد الإرسال من مسار الحالة.",
    "stuck": "راجع أول الطابور من لوحة الإدارة؛ لا تحذف السجل، فالاستئناف يكون من موضعه المسجل.",
    "exhausted": "راجع حالة التسليم في السجل ثم أعد الإرسال من مسار الحالة إن لزم.",
    "price_stream": "تحقق من اتصال مصدر السعر؛ عند عودته تُستأنف المتابعة من السجل دون فقد.",
    "stall_guard": "راجع سجل التشغيل؛ إن استمر الصمت أعد تشغيل الخدمة، فالاستئناف من السجل الدائم.",
    "tamper": "راجع مقتطف قبل/بعد في السجل الداخلي؛ البطاقة البديلة والسجل هما الحاضر.",
    "absence": "افتح رابط المنشور المسجل من السجل الداخلي؛ البديلة قائمة ولا إجراء عاجلاً.",
}


def _get(row: Any, key: str, default=None):
    if isinstance(row, Mapping):
        return row.get(key, default)
    return getattr(row, key, default)


def _dt(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        parsed = value
    elif value:
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def _duration_ar(seconds: float) -> str:
    total = max(0, int(seconds))
    if total < 60:
        return "أقل من دقيقة"
    minutes = total // 60
    if minutes < 60:
        return "دقيقة واحدة" if minutes == 1 else "دقيقتان" if minutes == 2 else f"{minutes} دقائق"
    hours, mins = divmod(minutes, 60)
    head = "ساعة واحدة" if hours == 1 else "ساعتان" if hours == 2 else f"{hours} ساعات"
    return head + (f" و{_duration_ar(mins * 60)}" if mins else "")


def _aden(value: datetime) -> str:
    return value.astimezone(timezone(timedelta(hours=3))).strftime("%Y-%m-%d %H:%M") + " بتوقيت عدن"


@dataclass(frozen=True)
class Incident:
    kind: str
    since: datetime
    detail_ar: str = ""

    def render(self, *, now: Optional[datetime] = None) -> str:
        now = now or datetime.now(timezone.utc)
        lines = [f"🚨 <b>إنذار تشغيلي: {_KIND_AR.get(self.kind, 'حدث تشغيلي')}</b>"]
        if self.detail_ar:
            lines.append(self.detail_ar)
        lines.append(f"الأثر: {_IMPACT_AR.get(self.kind, '')}")
        lines.append(f"منذ متى: {_duration_ar((now - self.since).total_seconds())} "
                     f"(من {_aden(self.since)})")
        lines.append(f"الإجراء: {_ACTION_AR.get(self.kind, '')}")
        return "\n".join(lines)


def path_bound_seconds(operation: str, status: str) -> float:
    if str(status).upper() == "PROCESSING":
        return PROCESSING_BOUND_SECONDS
    if str(operation).upper() == "UPDATE":
        return EDIT_BOUND_SECONDS
    return PUBLISH_BOUND_SECONDS


def _failure_start(row: Any) -> Optional[datetime]:
    payload = _get(row, "payload_json") or {}
    first_failed = _dt(payload.get("first_failed_at")) if isinstance(payload, Mapping) else None
    if str(_get(row, "status") or "").upper() == "PROCESSING":
        return _dt(_get(row, "updated_at")) or _dt(_get(row, "created_at"))
    if str(_get(row, "operation") or "").upper() == "UPDATE" and first_failed:
        return first_failed
    return first_failed or _dt(_get(row, "created_at"))


def _retry_after_waiting(row: Any, now: datetime) -> bool:
    payload = _get(row, "payload_json") or {}
    until = _dt(payload.get("retry_after_until")) if isinstance(payload, Mapping) else None
    if until and until > now:
        return True
    return "RETRY_AFTER" in str(_get(row, "last_error") or "").upper() and (
        _dt(_get(row, "next_attempt_at")) or now) > now


def _exhausted(row: Any) -> bool:
    operation = str(_get(row, "operation") or "").upper()
    payload = _get(row, "payload_json") or {}
    confirmed = payload.get("confirmed_failures") if isinstance(payload, Mapping) else None
    limit = ATTEMPT_LIMITS.get(operation, 5)
    if isinstance(confirmed, int) and confirmed >= limit:
        return True
    return str(_get(row, "status") or "").upper() == "FAILED" and (
        _get(row, "attempts") or 0) >= limit


def classify_delivery(row: Any, *, now: Optional[datetime] = None) -> Optional[Incident]:
    """Accumulated/exhausted for one projection row, or None inside bounds."""
    now = now or datetime.now(timezone.utc)
    status = str(_get(row, "status") or "").upper()
    if status == "SENT" or str(_get(row, "last_error") or "").upper() in _SUPERSEDED:
        return None
    if str(_get(row, "operation") or "").upper() == "DELIVERY_ALERT":
        return None  # never alarm about an alarm
    start = _failure_start(row)
    if start is None:
        return None
    if _exhausted(row):
        return Incident("exhausted", start, _where_ar(row))
    if status in {"PENDING", "RETRY", "PROCESSING", "FAILED"}:
        bound = path_bound_seconds(_get(row, "operation"), status)
        if (now - start).total_seconds() > bound:
            return Incident("accumulated", start, _where_ar(row))
    return None


def _where_ar(row: Any) -> str:
    title = _get(row, "channel_title")
    operation = str(_get(row, "operation") or "").upper()
    what = {"UPDATE": "تحرير بطاقة", "CREATE": "نشر بطاقة", "REPLY": "نشر إشعار حدث",
            "CLOSE": "نشر إشعار إغلاق", "REPLACE": "نشر بطاقة بديلة",
            "FOLLOWER_NOTICE": "إشعار خاص"}.get(operation, "تسليم")
    return f"{what}" + (f" في قناة «{title}»" if title else "") + " لم يكتمل داخل حده."


def classify_queue(rows, *, now: Optional[datetime] = None) -> Optional[Incident]:
    """Stuck = oldest queued item past its bound with no recorded progress.
    Respecting Retry-After inside the bound is never stuck."""
    now = now or datetime.now(timezone.utc)
    queued = [r for r in rows
              if str(_get(r, "status") or "").upper() in {"PENDING", "RETRY"}
              and str(_get(r, "operation") or "").upper() != "DELIVERY_ALERT"]
    if not queued:
        return None
    oldest = min(queued, key=lambda r: _dt(_get(r, "created_at")) or now)
    created = _dt(_get(oldest, "created_at"))
    if created is None:
        return None
    bound = path_bound_seconds(_get(oldest, "operation"), _get(oldest, "status"))
    age = (now - created).total_seconds()
    if age <= bound:
        return None  # inside its bound (incl. a Retry-After wait) — not stuck
    if _retry_after_waiting(oldest, now) and age <= bound:
        return None
    updated = _dt(_get(oldest, "updated_at")) or created
    progress = (_get(oldest, "attempts") or 0) > 0 or (updated - created).total_seconds() > 1
    if progress:
        return None
    return Incident("stuck", created, _where_ar(oldest))


def health_incidents(*, price_stream_age_seconds=None, guard_age_seconds=None,
                     now: Optional[datetime] = None) -> list[Incident]:
    now = now or datetime.now(timezone.utc)
    out = []
    if price_stream_age_seconds is not None and price_stream_age_seconds > PRICE_STREAM_BOUND_SECONDS:
        out.append(Incident("price_stream", now - timedelta(seconds=price_stream_age_seconds)))
    if guard_age_seconds is not None and guard_age_seconds > GUARD_BOUND_SECONDS:
        out.append(Incident("stall_guard", now - timedelta(seconds=guard_age_seconds)))
    return out


# --- durable grouping over the existing outbox (no second ledger) ---

def _admin_id() -> Optional[int]:
    from capitalguard.config import settings
    raw = str(getattr(settings, "TELEGRAM_ADMIN_CHAT_ID", "") or "").strip()
    return int(raw) if re.fullmatch(r"[1-9][0-9]{0,15}", raw) else None


def enqueue_incidents(session, incidents, *, now: Optional[datetime] = None,
                      admin_id: Optional[int] = None) -> dict:
    """First of a kind immediate; repeats inside the hour grouped (counted
    on the first alarm's record, summarized after the hour by the sweep).
    Returns {kind: 'immediate'|'grouped'}."""
    from capitalguard.infrastructure.db.models import PublicationDelivery
    now = now or datetime.now(timezone.utc)
    admin_id = admin_id or _admin_id()
    result = {}
    if not admin_id:
        return result
    for incident in incidents:
        recent = (session.query(PublicationDelivery)
                  .filter(PublicationDelivery.operation == "DELIVERY_ALERT",
                          PublicationDelivery.telegram_channel_id == admin_id,
                          PublicationDelivery.created_at >= now - timedelta(seconds=GROUP_WINDOW_SECONDS))
                  .order_by(PublicationDelivery.id.desc()).all())
        first = next((r for r in recent
                      if (r.payload_json or {}).get("ops_kind") == incident.kind
                      and (r.payload_json or {}).get("ops_first")), None)
        if first is not None:
            payload = dict(first.payload_json or {})
            payload["ops_grouped_count"] = int(payload.get("ops_grouped_count") or 0) + 1
            first.payload_json = payload
            result[incident.kind] = "grouped"
            continue
        bucket = int(now.timestamp()) // int(GROUP_WINDOW_SECONDS)
        key = f"ops-owner:{admin_id}:{incident.kind}:{bucket}"
        existing = session.query(PublicationDelivery).filter_by(idempotency_key=key).one_or_none()
        if existing is not None:
            payload = dict(existing.payload_json or {})
            payload["ops_grouped_count"] = int(payload.get("ops_grouped_count") or 0) + 1
            existing.payload_json = payload
            result[incident.kind] = "grouped"
            continue
        session.add(PublicationDelivery(
            recommendation_id=None, user_trade_id=None, telegram_channel_id=admin_id,
            operation="DELIVERY_ALERT", status="PENDING", idempotency_key=key,
            payload_json={"text": incident.render(now=now), "priority": 0,
                          "ops_kind": incident.kind, "ops_first": True,
                          "ops_first_at": now.isoformat(), "ops_grouped_count": 0},
            next_attempt_at=now, created_at=now, updated_at=now))
        result[incident.kind] = "immediate"
    session.flush()
    return result


def grouped_summaries_due(session, *, now: Optional[datetime] = None,
                          admin_id: Optional[int] = None) -> list[str]:
    """After the grouping hour, one Arabic summary per kind with repeats."""
    from capitalguard.infrastructure.db.models import PublicationDelivery
    now = now or datetime.now(timezone.utc)
    admin_id = admin_id or _admin_id()
    if not admin_id:
        return []
    rows = (session.query(PublicationDelivery)
            .filter(PublicationDelivery.operation == "DELIVERY_ALERT",
                    PublicationDelivery.telegram_channel_id == admin_id,
                    PublicationDelivery.created_at < now - timedelta(seconds=GROUP_WINDOW_SECONDS))
            .order_by(PublicationDelivery.id).all())
    sent = []
    for row in rows:
        payload = dict(row.payload_json or {})
        count = int(payload.get("ops_grouped_count") or 0)
        if not payload.get("ops_first") or not count or payload.get("ops_summary_sent"):
            continue
        kind = payload.get("ops_kind")
        text = (f"🚨 <b>إنذار تشغيلي مجمع: {_KIND_AR.get(kind, 'حدث تشغيلي')}</b>\n"
                f"تكرر {count} مرة إضافية خلال الساعة التالية للإنذار الأول، وجُمعت هنا بدل إغراقك بها.\n"
                f"الأثر: {_IMPACT_AR.get(kind, '')}\n"
                f"الإجراء: {_ACTION_AR.get(kind, '')}")
        key = f"ops-owner-summary:{admin_id}:{kind}:{row.id}"
        if session.query(PublicationDelivery.id).filter_by(idempotency_key=key).first() is None:
            session.add(PublicationDelivery(
                recommendation_id=None, user_trade_id=None, telegram_channel_id=admin_id,
                operation="DELIVERY_ALERT", status="PENDING", idempotency_key=key,
                payload_json={"text": text, "priority": 0, "ops_kind": kind,
                              "ops_summary": True},
                next_attempt_at=now, created_at=now, updated_at=now))
            sent.append(kind)
        payload["ops_summary_sent"] = True
        row.payload_json = payload
    session.flush()
    return sent


# --- owner / analyst read faces (record intact, nothing deleted) ---

def channel_projection_rows(session, *, analyst_id: Optional[int] = None) -> list[dict]:
    """Per-channel projection state; one channel's failure never hides another."""
    from capitalguard.infrastructure.db.models import Channel, PublicationDelivery
    query = session.query(Channel).filter(Channel.is_active.is_(True))
    if analyst_id is not None:
        query = query.filter(Channel.analyst_id == analyst_id)
    rows = []
    for channel in query.order_by(Channel.id).all():
        deliveries = (session.query(PublicationDelivery)
                      .filter(PublicationDelivery.telegram_channel_id == channel.telegram_channel_id)
                      .all())
        counts: dict[str, int] = {}
        live_notices: dict[Any, int] = {}
        for d in deliveries:
            counts[d.status] = counts.get(d.status, 0) + 1
            if d.operation in {"REPLY", "CLOSE"} and d.status == "SENT" and d.recommendation_id:
                live_notices[d.recommendation_id] = live_notices.get(d.recommendation_id, 0) + 1
        rows.append({
            "title": channel.title or "قناة بلا اسم",
            "sent": counts.get("SENT", 0), "pending": counts.get("PENDING", 0),
            "retry": counts.get("RETRY", 0), "processing": counts.get("PROCESSING", 0),
            "failed": counts.get("FAILED", 0),
            # coexistence: recommendations with more than one sent live notice
            "coexisting_references": sum(1 for n in live_notices.values() if n > 1),
        })
    return rows


def provider_usage_summary(session) -> dict:
    """Measured provider usage from recorded audit batches, or explicit null
    with a named reason — never an invented zero."""
    from capitalguard.infrastructure.db.models import HistoricalImportBatch
    calls = tokens = 0
    cost = 0.0
    seen = cost_seen = False
    reason = None
    for batch in session.query(HistoricalImportBatch).order_by(
            HistoricalImportBatch.id.desc()).limit(200).all():
        meta = batch.metadata_json or {}
        ai_cost = meta.get("ai_cost") if isinstance(meta, Mapping) else None
        if not isinstance(ai_cost, Mapping):
            continue
        seen = True
        if isinstance(ai_cost.get("provider_calls"), int):
            calls += ai_cost["provider_calls"]
        if isinstance(ai_cost.get("provider_tokens"), int):
            tokens += ai_cost["provider_tokens"]
        if isinstance(ai_cost.get("cost"), (int, float)):
            cost += float(ai_cost["cost"]); cost_seen = True
        reason = reason or ai_cost.get("provider_usage_unavailable_reason")
    if not seen:
        return {"provider_calls": None, "provider_tokens": None, "cost": None,
                "unavailable_reason": "لا قياس مزود مسجل بعد؛ يظهر عند أول تدقيق قناة طبيعي"}
    return {"provider_calls": calls, "provider_tokens": tokens,
            "cost": round(cost, 6) if cost_seen else None,
            "unavailable_reason": None if cost_seen else reason}


def owner_operations_text(session, *, now: Optional[datetime] = None) -> str:
    now = now or datetime.now(timezone.utc)
    lines = ["<b>حالة التشغيل والإسقاط</b>"]
    rows = channel_projection_rows(session)
    if not rows:
        lines.append("لا قنوات مرتبطة بعد.")
    for row in rows:
        parts = [f"قناة «{row['title']}»: وصل {row['sent']}"]
        if row["pending"] or row["retry"] or row["processing"]:
            parts.append(f"قيد التسليم {row['pending'] + row['retry'] + row['processing']}")
        if row["failed"]:
            parts.append(f"تعذر {row['failed']}")
        parts.append(f"إحالات متعايشة {row['coexisting_references']}")
        lines.append(" · ".join(parts))
    usage = provider_usage_summary(session)
    if usage["provider_calls"] is None:
        lines.append(f"قياس المزود: {usage['unavailable_reason']}.")
    else:
        cost = f" · الكلفة {usage['cost']}" if usage["cost"] is not None else " · الكلفة غير مقاسة بعد"
        lines.append(f"قياس المزود: {usage['provider_calls']} استدعاء · "
                     f"{usage['provider_tokens']} رمز{cost}.")
    lines.append(f"آخر قراءة {_aden(now)}.")
    return "\n".join(lines)


def owner_record_text(session, *, limit: int = 20) -> str:
    """Admin sees the whole internal record: full events, deleted channel
    notices with their text, failed attempts, tamper with its context.
    Read-only — nothing is deleted by viewing."""
    from capitalguard.infrastructure.db.models import PublicationDelivery, RecommendationEvent
    lines = ["<b>السجل الداخلي الكامل</b> (قراءة فقط، لا يُحذف منه شيء)"]
    events = (session.query(RecommendationEvent)
              .order_by(RecommendationEvent.id.desc()).limit(limit).all())
    lines.append(f"أحدث الأحداث الكاملة: {len(events)} حدثاً مسجلاً بتسلسله ووقته في السجل.")
    alarms = (session.query(PublicationDelivery)
              .filter(PublicationDelivery.operation.in_(
                  ("DELIVERY_ALERT", "POST_EDIT_ALERT", "POST_ABSENT")))
              .order_by(PublicationDelivery.id.desc()).limit(limit).all())
    tamper = [a for a in alarms if a.operation in {"POST_EDIT_ALERT", "POST_ABSENT"}]
    if tamper:
        lines.append("عبث وغياب بسياقه:")
        for a in tamper[:5]:
            text = str((a.payload_json or {}).get("text") or "")
            if text:
                lines.append(text[:600])
    failed = (session.query(PublicationDelivery)
              .filter(PublicationDelivery.status == "FAILED")
              .order_by(PublicationDelivery.id.desc()).limit(limit).all())
    if failed:
        lines.append(f"محاولات فاشلة محفوظة: {len(failed)} محاولة بأسبابها في السجل، لم تُحذف.")
        for d in failed[:5]:
            text = str((d.payload_json or {}).get("text") or "")
            if text:
                lines.append(f"نص إشعار محذوف/متعذر كما سُجل: {text[:400]}")
    deleted = [a for a in alarms if (a.payload_json or {}).get("previous_live_outcome") == "deleted"]
    if deleted:
        lines.append(f"إشعارات قناة حُذفت بعد استبدالها: {len(deleted)}، نصوصها باقية في السجل.")
    return "\n".join(lines)


def analyst_delivery_text(session, *, analyst_id: int) -> str:
    """An analyst-owner sees his channels' delivery, his alarms and his
    correction path — never his followers' trades or their data."""
    lines = ["<b>تسليم قنواتك</b>"]
    rows = channel_projection_rows(session, analyst_id=analyst_id)
    if not rows:
        lines.append("لا قنوات مرتبطة بحسابك بعد؛ اربط قناتك من /link_channel.")
    for row in rows:
        parts = [f"قناة «{row['title']}»: وصل {row['sent']}"]
        if row["pending"] or row["retry"] or row["processing"]:
            parts.append(f"قيد التسليم {row['pending'] + row['retry'] + row['processing']}")
        if row["failed"]:
            parts.append(f"تعذر {row['failed']} — راجع حالة التسليم في سجل التوصية")
        lines.append(" · ".join(parts))
    lines.append("إنذاراتك تصلك هنا فوراً عند تعذر تسليم أو عبث ببطاقة قناتك.")
    lines.append("تصحيحك: من لوحة التوصية بعد النشر، ويظهر القديم ← الجديد للتأكيد قبل أي تغيير.")
    return "\n".join(lines)


def periodic_summary_text(session, *, now: Optional[datetime] = None) -> str:
    now = now or datetime.now(timezone.utc)
    return ("<b>ملخص تشغيلي دوري</b>\n" + owner_operations_text(session, now=now)
            + "\nالإنذارات الفورية تصلك عند حدوثها، وتكراراتها تُجمع ساعة بعد أولها.")


def maybe_enqueue_periodic_summary(session, *, now: Optional[datetime] = None,
                                   admin_id: Optional[int] = None) -> bool:
    """Scheduled periodic summary: at most one per interval, durable."""
    from capitalguard.infrastructure.db.models import PublicationDelivery
    now = now or datetime.now(timezone.utc)
    admin_id = admin_id or _admin_id()
    if not admin_id:
        return False
    recent = (session.query(PublicationDelivery.id)
              .filter(PublicationDelivery.operation == "DELIVERY_ALERT",
                      PublicationDelivery.telegram_channel_id == admin_id,
                      PublicationDelivery.created_at >= now - timedelta(seconds=SUMMARY_INTERVAL_SECONDS))
              .all())
    for (row_id,) in recent:
        row = session.get(PublicationDelivery, row_id)
        if row is not None and (row.payload_json or {}).get("ops_periodic_summary"):
            return False
    bucket = int(now.timestamp()) // int(SUMMARY_INTERVAL_SECONDS)
    key = f"ops-owner-periodic:{admin_id}:{bucket}"
    if session.query(PublicationDelivery.id).filter_by(idempotency_key=key).first():
        return False
    session.add(PublicationDelivery(
        recommendation_id=None, user_trade_id=None, telegram_channel_id=admin_id,
        operation="DELIVERY_ALERT", status="PENDING", idempotency_key=key,
        payload_json={"text": periodic_summary_text(session, now=now), "priority": 5,
                      "ops_periodic_summary": True},
        next_attempt_at=now, created_at=now, updated_at=now))
    session.flush()
    return True


_price_stream_age_provider: Optional[Callable[[], Optional[float]]] = None
_guard_age_provider: Optional[Callable[[], Optional[float]]] = None


def set_health_providers(*, price_stream_age=None, guard_age=None) -> None:
    """Wired at boot from the live AlertService; absent = honestly unknown,
    never a fabricated outage or a fabricated healthy."""
    global _price_stream_age_provider, _guard_age_provider
    if price_stream_age is not None:
        _price_stream_age_provider = price_stream_age
    if guard_age is not None:
        _guard_age_provider = guard_age


def sweep(session, *, now: Optional[datetime] = None, admin_id: Optional[int] = None,
          price_stream_age_seconds=None, guard_age_seconds=None) -> dict:
    """One ops sweep over the durable outbox + health signals."""
    from capitalguard.infrastructure.db.models import PublicationDelivery
    now = now or datetime.now(timezone.utc)
    rows = (session.query(PublicationDelivery)
            .filter(PublicationDelivery.status.in_(("PENDING", "RETRY", "PROCESSING", "FAILED")))
            .order_by(PublicationDelivery.created_at).limit(500).all())
    # Channel titles for the face; a failing channel never blocks another.
    titles = {}
    try:
        from capitalguard.infrastructure.db.models import Channel
        titles = {c.telegram_channel_id: c.title for c in session.query(Channel).all()}
    except Exception:
        titles = {}
    incidents: list[Incident] = []
    seen_kinds: set[str] = set()
    for row in rows:
        incident = classify_delivery(
            {**{k: getattr(row, k) for k in
                ("operation", "status", "created_at", "updated_at", "next_attempt_at",
                 "attempts", "payload_json", "last_error")},
             "channel_title": titles.get(row.telegram_channel_id)}, now=now)
        if incident and incident.kind not in seen_kinds:
            incidents.append(incident); seen_kinds.add(incident.kind)
    stuck = classify_queue(rows, now=now)
    if stuck and stuck.kind not in seen_kinds:
        incidents.append(stuck)
    if price_stream_age_seconds is None and _price_stream_age_provider is not None:
        try:
            price_stream_age_seconds = _price_stream_age_provider()
        except Exception:
            price_stream_age_seconds = None
    if guard_age_seconds is None and _guard_age_provider is not None:
        try:
            guard_age_seconds = _guard_age_provider()
        except Exception:
            guard_age_seconds = None
    # Tamper/absence alarms already recorded by the post-edit audit feed
    # the same grouped owner alarm (their full context stays in the record).
    try:
        recent_alerts = (session.query(PublicationDelivery)
                         .filter(PublicationDelivery.operation.in_(("POST_EDIT_ALERT", "POST_ABSENT")),
                                 PublicationDelivery.created_at >= now - timedelta(seconds=GROUP_WINDOW_SECONDS))
                         .order_by(PublicationDelivery.created_at).all())
        for alert in recent_alerts:
            kind = "tamper" if alert.operation == "POST_EDIT_ALERT" else "absence"
            if kind not in seen_kinds:
                incidents.append(Incident(kind, _dt(alert.created_at) or now))
                seen_kinds.add(kind)
    except Exception:
        pass
    incidents.extend(health_incidents(price_stream_age_seconds=price_stream_age_seconds,
                                      guard_age_seconds=guard_age_seconds, now=now))
    result = enqueue_incidents(session, incidents, now=now, admin_id=admin_id)
    grouped = grouped_summaries_due(session, now=now, admin_id=admin_id)
    periodic = maybe_enqueue_periodic_summary(session, now=now, admin_id=admin_id)
    return {"incidents": result, "grouped_summaries": grouped, "periodic_summary": periodic}
