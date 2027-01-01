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

import json
import logging
import re
from html import escape

log = logging.getLogger(__name__)
from dataclasses import dataclass, replace as _dc_replace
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
# The outbox writer stamps SUPERSEDED_BY_NEWER_EVENT (publication_outbox_service
# SUPERSEDED); a superseded row is settled history replaced by a newer notice,
# never a retryable failure and never an accumulated-projection alarm. The
# bare "SUPERSEDED" spelling is kept for any legacy row.
_SUPERSEDED = {"SUPERSEDED", "SUPERSEDED_BY_NEWER_EVENT", "EDIT_BOUND_REPLACED"}
# Outbox terminal codes: Telegram may already hold the message; never
# re-send, never advise resending (publication_outbox_service rules).
_UNCONFIRMED_CODES = {
    "LIVE_LIFECYCLE_REPLY_UNCONFIRMED", "POST_EDIT_ALERT_UNCONFIRMED",
    "POST_ABSENCE_ALERT_UNCONFIRMED", "CREATE_SEND_UNCONFIRMED",
    "REPLACE_SEND_UNCONFIRMED", "PRIVATE_SEND_UNCONFIRMED",
    "TELEGRAM_SEND_UNCONFIRMED", "ORDERED_SPOT_SEND_UNCONFIRMED"}
_TERMINAL_CODES = {
    "LIVE_LIFECYCLE_REPLY_ANCHOR_BLOCKED": "anchor_blocked",
    "ORDERED_SPOT_DESTINATION_CHANGED": "destination_changed",
    "CARD_BUILD_FAILED": "card_build_failed",
    # Deliberate fail-before-send verdicts: nothing was sent, the row is
    # terminal by policy and must not count retryable or alarm accumulated.
    "SHADOW_NOT_ACTIVATED": "not_activated",
    "STRUCTURED_PLAN_NEEDS_A_PLAN_AWARE_CARD": "plan_card_unavailable",
    "NATIVE_SPOT_PAPER_ONLY": "paper_only",
    # Stale PROCESSING card edit that reached its confirmed-failure limit.
    "STALE_PROCESSING": "exhausted"}

_KIND_AR = {
    "accumulated": "إسقاط متراكم تجاوز حد مساره",
    "stuck": "عنصر عالق في أول الطابور",
    "exhausted": "استنفاد محاولات التسليم",
    "price_stream": "تعطل بث السعر",
    "stall_guard": "حارس التوقف رصد صمتاً",
    "tamper": "عبث ببطاقة قناة",
    "absence": "غياب منشور مسجل",
    "unconfirmed": "إسقاط غير مثبت الوصول",
    "anchor_blocked": "مرساة إشعار مفقودة",
    "destination_changed": "وجهة إشعار تغيّرت",
    "card_build_failed": "تعذّر بناء بطاقة",
    "not_activated": "توصية لم تُفعّل فلم تُنشر",
    "plan_card_unavailable": "بطاقة خطة غير متاحة لهذا الإشعار",
    "paper_only": "توصية ورقية لا تُنشر",
}
_IMPACT_AR = {
    "accumulated": "بطاقة أو إشعار لم يصل وجهته داخل حده؛ السجل والبطاقة الأحدث هما الحاضر، والتسليم وحده متأخر.",
    "stuck": "أقدم عنصر في الطابور لم يتقدم، فقد تتأخر العناصر خلفه في المسار نفسه؛ بقية القنوات لا تُحجب به.",
    "exhausted": "تسليم لم يصل بعد كل محاولاته؛ لا يُعاد تلقائياً حتى لا يتكرر، والسجل محفوظ كاملاً.",
    "price_stream": "لا أسعار حية جديدة تصل محرك المتابعة؛ الأحداث السعرية قد تتأخر حتى يعود البث، ولا يُخترع سعر.",
    "stall_guard": "حلقة المتابعة لم تُجب في حدها؛ قد تتأخر التنبيهات حتى تعود، والسجل الدائم لا يضيع.",
    "tamper": "بطاقة قناة عُدّلت أو حُذفت خارج النظام؛ أُعيد رسمها من السجل والحادث مسجل بسياقه.",
    "absence": "منشور مسجل تعذّر الوصول إليه عند الرد؛ لا يثبت ذلك حذفاً، ونُشرت بطاقة بديلة مرتبطة بالسجل.",
    "unconfirmed": "قد يكون تيليجرام سلّم الرسالة فعلاً؛ إعادة إرسالها قد تكررها، فهي نهائية بلا إعادة تلقائية والسجل محفوظ.",
    "anchor_blocked": "أصل الإشعار المحكوم غير موجود فلا مرساة للرد؛ الصندوق أوقف هذا الصف نهائياً ووجّه الإصلاح منفصلاً، والسجل محفوظ.",
    "destination_changed": "وجهة الإشعار المرتب تغيّرت عن المحكومة؛ الصندوق أوقف الصف نهائياً حتى لا يصل وجهة خاطئة، والسجل محفوظ.",
    "card_build_failed": "تعذّر بناء البطاقة من السجل؛ الصندوق أوقف الصف نهائياً بدل إرسال ناقص، والسجل محفوظ.",
    "not_activated": "لم يكتمل تفعيل التوصية فلم تُرسل بطاقتها؛ أُبلغ المحلل، والسجل محفوظ.",
    "plan_card_unavailable": "هذا الإشعار يحتاج بطاقة خطة واعية غير متاحة له؛ لم يُرسل ناقصاً، والسجل محفوظ.",
    "paper_only": "توصية ورقية بسياستها لا تُنشر في القنوات؛ لم يُرسل شيء، والسجل محفوظ.",
}
_ACTION_AR = {
    "accumulated": "راجع حالة إسقاط القناة من لوحة الإدارة؛ إن بقي متجاوزاً أعد الإرسال من مسار الحالة.",
    "stuck": "راجع أول الطابور من لوحة الإدارة؛ لا تحذف السجل، فالاستئناف يكون من موضعه المسجل.",
    "exhausted": "راجع حالة التسليم في السجل ثم أعد الإرسال من مسار الحالة إن لزم.",
    "price_stream": "تحقق من اتصال مصدر السعر؛ عند عودته تُستأنف المتابعة من السجل دون فقد.",
    "stall_guard": "راجع سجل التشغيل؛ إن استمر الصمت أعد تشغيل الخدمة، فالاستئناف من السجل الدائم.",
    "tamper": "راجع مقتطف قبل/بعد في السجل الداخلي؛ البطاقة البديلة والسجل هما الحاضر.",
    "absence": "افتح رابط المنشور المسجل من السجل الداخلي؛ البديلة قائمة ولا إجراء عاجلاً.",
    "unconfirmed": "راجع السجل الداخلي؛ لا تعيد الإرسال من مسار الحالة حتى يثبت عدم الوصول.",
    "anchor_blocked": "راجع إصلاح المرساة الموثق في السجل الداخلي؛ لا إعادة إرسال عامة لهذا الصف.",
    "destination_changed": "راجع ربط القناة المحكوم في السجل الداخلي؛ لا إعادة إرسال عامة لهذا الصف.",
    "card_build_failed": "راجع سبب البناء في السجل الداخلي وأصلح مصدره؛ لا إعادة إرسال عامة لهذا الصف.",
    "not_activated": "أنشئ التوصية من جديد إن لزم؛ لا إعادة إرسال عامة لهذا الصف.",
    "plan_card_unavailable": "راجع ربط حدث الخطة في السجل الداخلي؛ لا إعادة إرسال عامة لهذا الصف.",
    "paper_only": "لا إجراء؛ النشر ممنوع بسياسة التوصية الورقية.",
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
    # Stable identity of the underlying fact (delivery row / channel queue /
    # health episode). Polling the same unresolved fact is not a repeat;
    # a distinct fact of the same kind inside the hour is grouped.
    key: str = ""
    headline_ar: str = ""
    impact_ar: str = ""
    # Owner-injected acceptance drill (ops_drill): same classification,
    # grouping and delivery pipeline, honestly labelled in the alarm so
    # a designed failure is never mistaken for a real outage.
    drill: bool = False

    def render(self, *, now: Optional[datetime] = None) -> str:
        now = now or datetime.now(timezone.utc)
        lines = [f"🚨 <b>إنذار تشغيلي: {self.headline_ar or _KIND_AR.get(self.kind, 'حدث تشغيلي')}</b>"]
        if self.detail_ar:
            lines.append(self.detail_ar)
        lines.append(f"الأثر: {self.impact_ar or _IMPACT_AR.get(self.kind, '')}")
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


def _is_drill_row(row: Any) -> bool:
    payload = _get(row, "payload_json") or {}
    return bool(isinstance(payload, Mapping) and payload.get("ops_drill_row"))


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
    identity = _get(row, "id")
    def _key(kind):
        return f"delivery:{identity}:{kind}:{start.isoformat()}" if identity is not None else ""
    error_code = str(_get(row, "last_error") or "").upper()
    if error_code in _UNCONFIRMED_CODES:
        return Incident("unconfirmed", start, _where_ar(row), _key("unconfirmed"), drill=_is_drill_row(row))
    if error_code in _TERMINAL_CODES and status == "FAILED":
        kind = _TERMINAL_CODES[error_code]
        return Incident(kind, start, _where_ar(row), _key(kind), drill=_is_drill_row(row))
    if _exhausted(row):
        return Incident("exhausted", start, _where_ar(row), _key("exhausted"), drill=_is_drill_row(row))
    if status in {"PENDING", "RETRY", "PROCESSING", "FAILED"}:
        bound = path_bound_seconds(_get(row, "operation"), status)
        if (now - start).total_seconds() > bound:
            return Incident("accumulated", start, _where_ar(row), _key("accumulated"), drill=_is_drill_row(row))
    return None


def _where_ar(row: Any) -> str:
    title = _get(row, "channel_title")
    operation = str(_get(row, "operation") or "").upper()
    what = {"UPDATE": "تحرير بطاقة", "CREATE": "نشر بطاقة", "REPLY": "نشر إشعار حدث",
            "CLOSE": "نشر إشعار إغلاق", "REPLACE": "نشر بطاقة بديلة",
            "FOLLOWER_NOTICE": "إشعار خاص"}.get(operation, "تسليم")
    return f"{what}" + (f" في قناة «{escape(str(title))}»" if title else "") + " لم يكتمل داخل حده."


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
    if _retry_after_waiting(oldest, now):
        return None  # provider-ordered wait is recorded progress, not a stall
    updated = _dt(_get(oldest, "updated_at")) or created
    progress = (_get(oldest, "attempts") or 0) > 0 or (updated - created).total_seconds() > 1
    if progress:
        return None
    identity = _get(oldest, "id")
    key = f"queue:{identity}:{created.isoformat()}" if identity is not None else ""
    return Incident("stuck", created, _where_ar(oldest), key, drill=_is_drill_row(oldest))


def classify_queues(rows, *, now: Optional[datetime] = None) -> list[Incident]:
    """One stuck incident per destination queue: parallel channels are
    distinct facts and never collapse into a single alarm."""
    by_destination: dict[Any, list] = {}
    for row in rows:
        by_destination.setdefault(_get(row, "telegram_channel_id"), []).append(row)
    out = []
    for destination_rows in by_destination.values():
        incident = classify_queue(destination_rows, now=now)
        if incident is not None:
            out.append(incident)
    return out


def health_incidents(*, price_stream_age_seconds=None, guard_age_seconds=None,
                     price_stream_state=None, guard_state=None,
                     price_stream_episode_id=None, guard_episode_id=None,
                     now: Optional[datetime] = None) -> list[Incident]:
    """Separate evidence, stable episode identity from the source, and
    headline/impact assert only what the evidence proves."""
    now = now or datetime.now(timezone.utc)
    out = []
    stream_age = price_stream_age_seconds
    # idle_no_symbols: current index, zero triggers, nothing subscribed
    # — no tick is expected, so silence is not an incident.
    if price_stream_state == "idle_no_symbols":
        stream_age = None
    if stream_age is not None and stream_age > PRICE_STREAM_BOUND_SECONDS:
        since = now - timedelta(seconds=stream_age)
        key = f"health:price_stream:{price_stream_episode_id}" if price_stream_episode_id else f"health:price_stream:{price_stream_state or 'known'}:{since.isoformat()}"
        if price_stream_state == "unknown_no_tick":
            out.append(Incident("price_stream", since,
                                "لم يصل أول سعر بعد منذ بدء المتابعة.",
                                key, "حالة بث السعر غير معروفة بعد",
                                "لا دليل بعد على انقطاع مؤكد ولا على سلامة البث؛ الأحداث السعرية لا تُحسب بسعر مخترع حتى يصل أول سعر."))
        elif price_stream_state == "unknown":
            out.append(Incident("price_stream", since,
                                "تعذّرت قراءة حالة بث السعر من مصدر الصحة.",
                                key, "حالة بث السعر غير معروفة",
                                "لا يُدّعى انقطاع مؤكد؛ قد تتأخر الأحداث السعرية إن كان البث متوقفاً فعلاً، ولا يُخترع سعر."))
        else:
            out.append(Incident("price_stream", since, "", key))
    guard_age = guard_age_seconds
    if guard_age is not None and guard_age > GUARD_BOUND_SECONDS and guard_state in {"stopped", "unknown", None}:
        since = now - timedelta(seconds=guard_age)
        key = f"health:stall_guard:{guard_episode_id}" if guard_episode_id else f"health:stall_guard:{guard_state or 'age'}:{since.isoformat()}"
        if guard_state == "unknown":
            out.append(Incident("stall_guard", since,
                                "تعذّرت قراءة حالة حلقة المتابعة من مصدر الصحة.",
                                key, "حالة حلقة المتابعة غير معروفة",
                                "لا يُدّعى توقف مؤكد؛ إن كانت الحلقة متوقفة فعلاً فقد تتأخر التنبيهات، والسجل الدائم لا يضيع."))
        elif guard_state == "stopped":
            out.append(Incident("stall_guard", since,
                                "نبض حلقة المتابعة نفسه توقف؛ هذا دليل الحارس وحده، لا استنتاج من غياب الأسعار.",
                                key))
        else:
            out.append(Incident("stall_guard", since, "", key))
    return out


# --- durable grouping over the existing outbox (no second ledger) ---

def _admin_id() -> Optional[int]:
    from capitalguard.config import settings
    raw = str(getattr(settings, "TELEGRAM_ADMIN_CHAT_ID", "") or "").strip()
    return int(raw) if re.fullmatch(r"[1-9][0-9]{0,15}", raw) else None


def enqueue_incidents(session, incidents, *, now: Optional[datetime] = None,
                      admin_id: Optional[int] = None) -> dict:
    """First distinct fact of a kind immediate; distinct repeats inside
    the hour grouped once each; polling the same unresolved fact is
    neither a repeat nor a new alarm after the hour.
    Returns {kind: 'immediate'|'grouped'|'known'} (immediate wins)."""
    from capitalguard.infrastructure.db.models import PublicationDelivery
    now = now or datetime.now(timezone.utc)
    admin_id = admin_id or _admin_id()
    result = {}
    if not admin_id:
        return result
    alarms = (session.query(PublicationDelivery)
              .filter(PublicationDelivery.operation == "DELIVERY_ALERT",
                      PublicationDelivery.telegram_channel_id == admin_id)
              .order_by(PublicationDelivery.id).all())
    firsts = [r for r in alarms if (r.payload_json or {}).get("ops_first")]
    known_keys = set()
    for row in firsts:
        payload = row.payload_json or {}
        if payload.get("ops_incident_key"):
            known_keys.add(payload["ops_incident_key"])
        known_keys.update(payload.get("ops_grouped_keys") or [])
    rank = {"known": 0, "grouped": 1, "immediate": 2}
    def note(kind, status):
        if rank[status] > rank.get(result.get(kind), -1):
            result[kind] = status
    for incident in incidents:
        key = incident.key or f"{incident.kind}:{incident.since.isoformat()}:{incident.detail_ar}"
        if key in known_keys:
            note(incident.kind, "known")
            continue
        evidence = incident.headline_ar or _KIND_AR.get(incident.kind, "")
        recent = [r for r in firsts
                  if (r.payload_json or {}).get("ops_kind") == incident.kind
                  and ((r.payload_json or {}).get("ops_headline") or _KIND_AR.get(incident.kind, "")) == evidence
                  and (_dt(r.created_at) or now) >= now - timedelta(seconds=GROUP_WINDOW_SECONDS)]
        if recent:
            first = recent[-1]
            payload = dict(first.payload_json or {})
            grouped_keys = list(payload.get("ops_grouped_keys") or [])
            grouped_keys.append(key)
            payload["ops_grouped_keys"] = grouped_keys
            payload["ops_grouped_count"] = len(grouped_keys)
            first.payload_json = payload
            known_keys.add(key)
            note(incident.kind, "grouped")
            continue
        bucket = int(now.timestamp()) // int(GROUP_WINDOW_SECONDS)
        idem = f"ops-owner:{admin_id}:{incident.kind}:{bucket}:{abs(hash(key)) % 10**12}"
        existing = session.query(PublicationDelivery).filter_by(idempotency_key=idem).one_or_none()
        if existing is not None:
            note(incident.kind, "known")
            known_keys.add(key)
            continue
        text = incident.render(now=now)
        if incident.drill:
            text = DRILL_LABEL_AR + "\n" + text
        row = PublicationDelivery(
            recommendation_id=None, user_trade_id=None, telegram_channel_id=admin_id,
            operation="DELIVERY_ALERT", status="PENDING", idempotency_key=idem,
            payload_json={"text": text, "priority": 0,
                          "ops_drill": bool(incident.drill),
                          "ops_kind": incident.kind, "ops_first": True,
                          "ops_headline": incident.headline_ar or _KIND_AR.get(incident.kind, ""),
                          "ops_impact": incident.impact_ar or _IMPACT_AR.get(incident.kind, ""),
                          "ops_incident_key": key,
                          "ops_first_at": now.isoformat(), "ops_grouped_count": 0,
                          "ops_grouped_keys": []},
            next_attempt_at=now, created_at=now, updated_at=now)
        session.add(row); session.flush()
        firsts.append(row)
        known_keys.add(key)
        note(incident.kind, "immediate")
    session.flush()
    return result


def grouped_summaries_due(session, *, now: Optional[datetime] = None,
                          admin_id: Optional[int] = None) -> list[str]:
    """After the grouping hour, exactly one Arabic summary per first
    alarm that grouped distinct repeats."""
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
        grouped_keys = payload.get("ops_grouped_keys") or []
        count = len(grouped_keys) if grouped_keys else int(payload.get("ops_grouped_count") or 0)
        if not payload.get("ops_first") or not count or payload.get("ops_summary_sent"):
            continue
        kind = payload.get("ops_kind")
        headline = payload.get("ops_headline") or _KIND_AR.get(kind, "حدث تشغيلي")
        impact = payload.get("ops_impact") or _IMPACT_AR.get(kind, "")
        text = ((DRILL_LABEL_AR + "\n") if payload.get("ops_drill") else "") + (
                f"🚨 <b>إنذار تشغيلي مجمع: {headline}</b>\n"
                f"وقع {count} حدثاً متميزاً إضافياً بالدليل نفسه خلال الساعة التالية للإنذار الأول، وجُمعت هنا بدل إغراقك بها.\n"
                f"الأثر: {impact}\n"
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
    """Per-channel projection outcomes; one channel's failure never
    hides another.  A predecessor whose deletion is confirmed is not
    coexisting; a historically superseded row is not a current failure."""
    from capitalguard.infrastructure.db.models import Channel, PublicationDelivery
    query = session.query(Channel).filter(Channel.is_active.is_(True))
    if analyst_id is not None:
        query = query.filter(Channel.analyst_id == analyst_id)
    rows = []
    for channel in query.order_by(Channel.id).all():
        from sqlalchemy import or_ as _or
        deliveries = (session.query(PublicationDelivery)
                      .filter(PublicationDelivery.telegram_channel_id == channel.telegram_channel_id,
                              _or(PublicationDelivery.last_error.is_(None),
                                  PublicationDelivery.last_error.notin_(tuple(_SUPERSEDED))))
                      .all())
        deleted_predecessors = set()
        for d in deliveries:
            payload = d.payload_json or {}
            if payload.get("previous_live_outcome") == "deleted" and payload.get("previous_live_delivery_id"):
                deleted_predecessors.add(payload["previous_live_delivery_id"])
        counts: dict[str, int] = {}
        live_notices: dict[Any, int] = {}
        failed_terminal = failed_retryable = 0
        for d in deliveries:
            if str(d.last_error or "").upper() in _SUPERSEDED:
                continue  # historical, replaced — not a current outcome
            counts[d.status] = counts.get(d.status, 0) + 1
            if d.status == "FAILED":
                if (_exhausted(d) or str(d.last_error or "").upper() in _UNCONFIRMED_CODES
                        or str(d.last_error or "").upper() in _TERMINAL_CODES):
                    failed_terminal += 1
                else:
                    failed_retryable += 1
            if (d.operation in {"REPLY", "CLOSE"} and d.status == "SENT"
                    and d.recommendation_id and d.id not in deleted_predecessors
                    and not (d.payload_json or {}).get("ordered_spot_notice")):
                live_notices[d.recommendation_id] = live_notices.get(d.recommendation_id, 0) + 1
        rows.append({
            "title": channel.title or "قناة بلا اسم",
            "sent": counts.get("SENT", 0), "pending": counts.get("PENDING", 0),
            "retry": counts.get("RETRY", 0), "processing": counts.get("PROCESSING", 0),
            "failed": failed_terminal, "failed_retryable": failed_retryable,
            "coexisting_references": sum(1 for n in live_notices.values() if n > 1),
        })
    return rows


_PROVIDER_REASON_AR = {
    "PROVIDER_USAGE_NOT_REPORTED": "المزود لم يبلّغ عن الاستخدام",
    "PROVIDER_COST_NOT_REPORTED": "المزود لم يبلّغ عن الكلفة",
    "PROVIDER_COST_CURRENCY_MISMATCH": "عملات الكلفة المسجلة غير موحدة",
}


def provider_usage_summary(session, *, scope_limit: int = 200) -> dict:
    """Measured provider usage over a declared scope (latest audit
    batches), or explicit null with a named Arabic reason.  A part is
    a total only when every batch in scope measured it; a partial sum
    is labelled partial with its coverage, never presented as total,
    and unknown is never a fabricated zero."""
    from capitalguard.infrastructure.db.models import HistoricalImportBatch
    batches = (session.query(HistoricalImportBatch)
               .order_by(HistoricalImportBatch.id.desc()).limit(scope_limit).all())
    scope = len(batches)
    parts = {"provider_calls": [], "provider_tokens": [], "provider_cost": []}
    cost_by_currency: dict[str, list] = {}
    currencies = set()
    reason = None
    for batch in batches:
        meta = batch.metadata_json or {}
        ai_cost = meta.get("ai_cost") if isinstance(meta, Mapping) else None
        if not isinstance(ai_cost, Mapping):
            continue
        for field in parts:
            value = ai_cost.get(field)
            if isinstance(value, bool):
                continue
            if field == "provider_cost":
                if isinstance(value, (int, float)):
                    parts[field].append(float(value))
                    currency = ai_cost.get("provider_cost_currency")
                    if currency:
                        currencies.add(currency)
                        cost_by_currency.setdefault(currency, []).append(float(value))
            elif isinstance(value, int):
                parts[field].append(value)
        reason = reason or ai_cost.get("provider_usage_unavailable_reason")
    def total(field):
        values = parts[field]
        return sum(values) if scope and len(values) == scope else None
    cost = total("provider_cost")
    if cost is not None and len(currencies) > 1:
        cost = None
        reason = reason or "PROVIDER_COST_CURRENCY_MISMATCH"
    complete = scope > 0 and all(len(v) == scope for v in parts.values()) and cost is not None
    return {
        "scope_batches": scope,
        "provider_calls": total("provider_calls"),
        "provider_tokens": total("provider_tokens"),
        "cost": round(cost, 6) if cost is not None else None,
        "currency": next(iter(currencies)) if cost is not None and len(currencies) == 1 else None,
        "partial": {field: {"sum": sum(values), "measured_batches": len(values)}
                    for field in ("provider_calls", "provider_tokens")
                    for values in [parts[field]] if values and len(values) < scope},
        # Cost partials are per currency only — never summed across currencies.
        "partial_cost_by_currency": {
            currency: {"sum": round(sum(values), 6), "measured_batches": len(values)}
            for currency, values in sorted(cost_by_currency.items())
            if len(parts["provider_cost"]) < scope or len(currencies) > 1},
        "complete": complete,
        "unavailable_reason": (None if complete else
                               _PROVIDER_REASON_AR.get(reason) or
                               ("لا دفعات تدقيق مسجلة بعد؛ يظهر القياس عند أول تدقيق قناة طبيعي"
                                if scope == 0 else
                                "قياس المزود غير مكتمل في كل دفعات النطاق المعلن")),
    }


def _pack_lines(lines, *, budget: int = 2800) -> list[list[str]]:
    """Stable size-aware pages over rendered lines (Telegram 4096)."""
    pages, current, size = [], [], 0
    for line in lines:
        if current and size + len(line) + 1 > budget:
            pages.append(current); current, size = [], 0
        current.append(line); size += len(line) + 1
    if current or not pages:
        pages.append(current)
    return pages


def _number_face(value, *, max_len: int = 18) -> str:
    """Bounded rendered number: normal values verbatim, monster
    magnitudes compressed with a declared ellipsis so no single
    count can push the owner face past Telegram's 4096 limit."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, float) and (
            value != value or value in (float("inf"), float("-inf"))):
        return "غير متاح"
    if isinstance(value, int) and abs(value) >= 10 ** (max_len - 1):
        # Compare before converting: str() of a >4300-digit int raises.
        bound = 10 ** (max_len - 1) - 1
        return f">{bound}…" if value > 0 else f"<-{bound}…"
    text = str(value)
    return text if len(text) <= max_len else text[:max_len - 1] + "…"


def _seconds_face(value) -> str:
    """Bounded whole-seconds face; non-finite ages are unavailable,
    never an int(inf) crash or a 300-digit rendering."""
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return "غير متاح"
    if value != value or value in (float("inf"), float("-inf")):
        return "غير متاح"
    if abs(value) >= 10 ** 15:
        return ("أكثر من 1000000000000000" if value > 0
                else "أقل من -1000000000000000")
    return str(int(value))


def _title_face(title) -> str:
    # Cap the RENDERED (escaped) length: a title of bare "&" characters
    # would otherwise expand five-fold past any page budget.
    text = str(title)
    rendered, truncated = "", len(text) > 100
    for char in text[:100]:
        piece = escape(char)
        if len(rendered) + len(piece) > 120:
            truncated = True
            break
        rendered += piece
    return rendered + ("…" if truncated else "")


def _latest_stream_price_line(latest_quote, now: datetime) -> str:
    """Last stream tick with symbol/source/Aden time, or declared absence.

    The retained in-memory tick is the liveness evidence: its age is
    stated, so a stalled stream can never read as a fresh price.
    """
    quote = latest_quote
    observed = getattr(quote, 'observed_at', None)
    price = getattr(quote, 'price', None)
    symbol = getattr(quote, 'symbol', None)
    if quote is None or not isinstance(observed, datetime) \
            or observed.utcoffset() is None or price is None or not symbol:
        return "آخر سعر بث: غير متاح في ذاكرة البث الآن؛ لا دليل سعر طازج."
    from capitalguard.infrastructure.market.card_quotes import price_source_label
    aden = observed.astimezone(timezone.utc) + timedelta(hours=3)
    age = max(0, int((now - observed).total_seconds()))
    price_text = f"{price:,.2f}" if isinstance(price, (int, float)) else str(price)
    try:
        from decimal import Decimal, InvalidOperation
        price_text = f"{Decimal(str(price)):,.2f}".rstrip('0').rstrip('.')
    except (InvalidOperation, ValueError, ArithmeticError) as exc:
        # Declared fallback: keep the plain price text above; a malformed
        # retained tick must not break the ops face, but is never silent.
        log.warning("ops last stream price format fallback for %s: %s",
                    symbol, type(exc).__name__)
    if len(price_text) > 40:
        price_text = price_text[:40] + "…"
    return (f"آخر سعر بث: {escape(str(symbol)[:40])} {price_text} · "
            f"المصدر: {price_source_label(getattr(quote, 'source', None), getattr(quote, 'market', None))} · "
            f"{aden:%Y-%m-%d %H:%M:%S} بتوقيت عدن · قبل {age} ثانية.")


_FEED_NAME_RE = re.compile(r"^[A-Za-z0-9_:\.\-]{1,40}$")
_FEED_REASON_AR = {
    "CONTINUITY": "انقطاع استمرارية التسلسل",
    "PAGE_GUARD": "تجاوز حد صفحات الملء",
    "BACKFILL_DEADLINE": "تجاوز حد زمن حلقة الاسترداد المعلن",
    "BACKFILL_DISTANCE": "تجاوز حد مسافة الاسترداد المعلن",
    "INVALID_SEQUENCE": "تسلسل استرداد غير صالح",
    "INVALID_TIMESTAMP": "طابع زمني غير صالح في الاسترداد",
    "UNEXPECTED_RESPONSE_SHAPE": "شكل رد REST غير متوقع",
    "REST_PAUSED_RETRY_AFTER": "REST موقوف مؤقتاً بمهلة Retry-After",
}


def _feed_names(names, *, cap: int = 4, char_budget: int = 120) -> str:
    """Escaped symbol names, bounded by count AND rendered characters.

    Ten 20-character symbols per market across every subscription list
    overflowed Telegram's 4096 limit (reviewer case, 2026-12-26), so a
    count cap alone is not a bound: names are shown until either cap
    is hit and the remainder is declared as «وN أخرى», never dropped
    silently."""
    cleaned = [str(n) for n in (names or []) if _FEED_NAME_RE.match(str(n))]
    if not cleaned:
        return "لا شيء"
    shown: list[str] = []
    size = 0
    for name in cleaned:
        if len(shown) >= cap:
            break
        piece = escape(name)
        extra = len(piece) + (2 if shown else 0)
        remaining = len(cleaned) - len(shown) - 1
        reserve = len(f" و{remaining} أخرى") if remaining else 0
        if shown and size + extra + reserve > char_budget:
            break
        shown.append(piece)
        size += extra
    if not shown:
        return f"{len(cleaned)} أخرى"
    text = "، ".join(shown)
    if len(cleaned) > len(shown):
        text += f" و{len(cleaned) - len(shown)} أخرى"
    return text


# Event-log chain / checkpoint outcome codes are internal names the
# owner must see named (anchor verification 2027-01-01): a count of
# problem scopes alone never told the owner an anchor problem from
# any other chain problem.  Codes render only when they match this
# bounded shape -- a raw message or secret can never ride through.
_FEED_CODE_RE = re.compile(r"^[A-Za-z0-9_:\.\-+!=]{1,80}$")
_ANCHOR_CODE_PREFIXES = ("tail_anchor", "tail_batch_deleted",
                         "unanchored_", "anchor_", "anchored_")
_CHAIN_PROBLEM_AR = {
    "tail_anchor_missing": "مرساة ذيل مفقودة",
    "unanchored_tail_batch": "دفعة ذيل غير مرسوّة",
    "anchor_tampered": "مرساة معدّلة",
    "tail_batch_deleted": "دفعة الذيل المرسوّة محذوفة",
    "anchored_head_mismatch": "عدم تطابق رأس الدفعة المرسوّة",
    "anchored_event_total_mismatch": "عدم تطابق مجموع أحداث المرساة",
    "missing_batch_seq": "دفعة مفقودة في التسلسل",
    "prev_link_broken": "رابط بصمة سابق مكسور",
    "batch_range_overlaps_previous": "تداخل نطاق دفعة مع سابقتها",
    "count_mismatch": "عدم تطابق عدد أحداث دفعة",
    "event_tampered": "حدث معدّل",
    "batch_tampered": "دفعة معدّلة",
    "verify_failed": "فشل تحقق السلسلة",
    "gap": "فجوة قبل نقطة التقدم",
    "conflict": "تعارض نقطة تقدم",
    "stale_generation": "جيل ملكية قديم",
    "not_acquired": "ملكية نقطة التقدم غير مكتسبة",
    "unverified_batch": "دفعة غير متحقق منها",
    "invalid_interval": "فترة نقطة تقدم غير صالحة",
    "result_writer_required": "كاتب نتائج نقطة التقدم مطلوب",
    "late_refill_batch": "دفعة إعادة ملء متأخرة تحت العلامة",
    "missing_result_rows": "صفوف نتائج غير مثبتة",
    "error": "خطأ نقطة تقدم",
}


def _is_anchor_code(code: str) -> bool:
    return code.startswith(_ANCHOR_CODE_PREFIXES)


def _code_face(code) -> str:
    """Arabic name plus the exact internal code, bounded; an
    unrecognized-but-well-formed code still renders named, and a
    malformed value renders as unnamed, never verbatim."""
    text = str(code or "")
    if not _FEED_CODE_RE.match(text):
        return "سبب غير مسمّى"
    label = _CHAIN_PROBLEM_AR.get(text.split(":", 1)[0])
    if label:
        return f"{label} ({escape(text)})"
    return escape(text)


def _feed_time(value) -> str:
    # Durable evidence stores ISO strings (JSON), live diagnostics carry
    # datetimes; both render. A naive or unparsable value stays honestly
    # unavailable rather than guessing a zone.
    if isinstance(value, str) and 0 < len(value) <= 40:
        try:
            value = datetime.fromisoformat(
                value[:-1] + "+00:00" if value.endswith(("Z", "z"))
                else value)
        except ValueError:
            return "الوقت غير متاح"
    if isinstance(value, datetime) and value.utcoffset() is not None:
        aden = value.astimezone(timezone.utc) + timedelta(hours=3)
        return f"{aden:%Y-%m-%d %H:%M:%S} بتوقيت عدن"
    return "الوقت غير متاح"


def _feed_error_face(record) -> str:
    """Type/code only: a raw message, URL or secret can never render."""
    if not isinstance(record, Mapping):
        return "غير متاح"
    error_type = str(record.get("error_type") or "")
    if not _FEED_NAME_RE.match(error_type):
        error_type = "نوع الخطأ غير متاح"
    parts = [escape(error_type)]
    http_status = record.get("http_status")
    if type(http_status) is int and 100 <= http_status <= 599:
        parts.append(f"رمز HTTP {http_status}")
    close_code = record.get("close_code")
    if type(close_code) is int and 1000 <= close_code <= 4999:
        parts.append(f"رمز إغلاق {close_code}")
    reason = _FEED_REASON_AR.get(str(record.get("reason_code") or ""))
    if reason:
        parts.append(reason)
    venue_code = record.get("venue_code")
    if type(venue_code) is int:
        parts.append(f"رمز المنصة {venue_code}")
    phase = {"handshake": "مرحلة المصافحة",
             "subscribe": "مرحلة إعداد الاشتراك",
             "recv": "مرحلة الاستقبال",
             "unknown": "المرحلة غير مسماة"}.get(str(record.get("phase") or ""))
    if phase:
        parts.append(phase)
    return " · ".join(parts)


def feed_diagnosis_lines(feed, *, name_cap: int = 4,
                         name_budget: int = 120,
                         max_clients: int = 4) -> list:
    """Arabic owner lines naming the feed failure layer, or declaring
    each missing source unavailable. Owner face only: symbol names
    and error types live here, never on the public /ready."""
    if not isinstance(feed, Mapping):
        return ["تشخيص البث: غير متاح الآن (مصدر حالة البث لم يصل)؛ "
                "لا يُستنتج سبب من غيابه."]
    lines = []
    watched = feed.get("watched_keys") or []
    triggers = feed.get("active_trigger_count")
    trigger_face = _number_face(triggers) if type(triggers) is int else "غير متاح"
    lines.append(f"الرموز المراقبة: {len(watched)} ({_feed_names(watched, cap=name_cap, char_budget=name_budget)}) · "
                 f"محفزات نشطة: {trigger_face}.")
    degraded = feed.get("degraded_symbols") or []
    if degraded:
        lines.append(f"الرموز المتدهورة: {len(degraded)} "
                     f"({_feed_names(degraded, cap=name_cap, char_budget=name_budget)})؛ التقييم معلّق لها حتى "
                     "اكتمال المزامنة.")
    else:
        lines.append("الرموز المتدهورة: لا شيء.")
    blind = feed.get("feed_blind")
    blind_state = feed.get("feed_blind_state")
    uptime = feed.get("uptime_seconds")
    uptime_face = (f"عمر العملية {_seconds_face(uptime)} ثانية"
                   if isinstance(uptime, (int, float)) else "عمر العملية غير متاح")

    def _blind_market_names(value) -> list:
        # Only the two judged markets may render; anything else in
        # the snapshot is dropped, never echoed onto the face.
        names = []
        if isinstance(value, (list, tuple)):
            for name in value:
                if name in ("Futures", "Spot") and name not in names:
                    names.append(name)
        return names

    def _blind_trigger_clause(names) -> str:
        # The claim is always scoped to the named market(s) (or,
        # for a snapshot without names, to the triggers themselves)
        # and to the proven shape -- a disconnected socket or a
        # stale tick is never described as "no tick ever" -- so it
        # can never contradict the other market's live tick shown
        # in the same reading.
        reasons = feed.get("feed_blind_reasons")
        reasons = reasons if isinstance(reasons, Mapping) else {}
        scoped = [(name, reasons.get(name)) for name in names] \
            or [(None, next(iter(reasons.values()), None))]
        clauses = []
        for name, reason in scoped:
            subject = f"محفزات {name} نشطة" if name else "محفزات نشطة"
            if reason == "disconnected":
                clauses.append(
                    f"{subject} وبث {name} منقطع" if name
                    else f"{subject} والبث منقطع")
            elif reason == "stale_tick":
                clauses.append(
                    f"{subject} وآخر تيك موجه لـ{name} قديم" if name
                    else f"{subject} وآخر تيك موجه قديم")
            elif len(names) > 1 and name == names[0] \
                    and all(r in (None, "no_tick")
                            for _n, r in scoped):
                clauses.append(
                    "محفزات نشطة فيهما بلا أي تيك موجه لهما")
                break
            else:
                clauses.append(f"{subject} بلا أي تيك موجه لها")
        return "؛ ".join(clauses)

    blind_markets = _blind_market_names(feed.get("feed_blind_markets"))
    pending_markets = _blind_market_names(
        feed.get("feed_blind_pending_markets"))
    if blind is True or blind_state == "confirmed":
        still_pending = [name for name in pending_markets
                         if name not in blind_markets]
        pending_face = (
            f"؛ وإنذار مبكر في {' و'.join(still_pending)} لم يكتمل "
            "تأكيده بعد" if still_pending else "")
        confirmed_scope = (
            f" في {' و'.join(blind_markets)}: " if blind_markets else ": ")
        lines.append("عمى البث: نعم — عمى مؤكد" + confirmed_scope
                     + _blind_trigger_clause(blind_markets) + " "
                     "بعد مهلة البدء واكتمال تأكيد 60 ثانية للحالة "
                     f"بين /ready ووجه المالك{pending_face} "
                     f"({uptime_face}).")
    elif blind_state == "early_warning":
        remaining = feed.get("feed_blind_confirm_remaining_seconds")
        remaining_face = (
            f"يكتمل التأكيد بعد {_seconds_face(remaining)} ثانية إن استمر"
            if isinstance(remaining, (int, float))
            else "موعد اكتمال التأكيد غير متاح في هذه اللقطة")
        pending_scope = (
            f"في {' و'.join(pending_markets)} " if pending_markets else "")
        lines.append(f"عمى البث: إنذار مبكر {pending_scope}— ليس عمى "
                     f"مؤكداً بعد: {_blind_trigger_clause(pending_markets)}، ولم "
                     "يكتمل تأكيد 60 ثانية للحالة بين /ready "
                     f"ووجه المالك؛ {remaining_face} ({uptime_face}).")
    elif blind is False:
        lines.append(f"عمى البث: لا ({uptime_face}).")
    else:
        lines.append("عمى البث: لم يُحسم بعد — داخل مهلة البدء أو "
                     f"بلا طابع بدء ({uptime_face})؛ لا يُستنتج عمى "
                     "من هذه اللقطة.")
    tick_age = feed.get("last_tick_age_seconds")
    ages_by_market = feed.get("last_tick_age_seconds_by_market")
    market_age_parts = []
    if isinstance(ages_by_market, Mapping):
        for name in ("Futures", "Spot"):
            if name not in ages_by_market:
                continue
            age = ages_by_market.get(name)
            if isinstance(age, (int, float)) and not isinstance(age, bool):
                market_age_parts.append(
                    f"{name} {_seconds_face(age)} ثانية")
            else:
                market_age_parts.append(
                    f"{name} لا تيك موجه في هذه العملية بعد")
    if len(market_age_parts) > 1:
        # Per-market ages: a dead market and a live one are each
        # named, so neither hides behind the other's tick.
        lines.append("عمر آخر تيك موجه لكل سوق: "
                     + " · ".join(market_age_parts) + ".")
    elif isinstance(tick_age, (int, float)):
        lines.append(f"عمر آخر تيك موجه: {_seconds_face(tick_age)} ثانية.")
    else:
        lines.append("عمر آخر تيك موجه: لا تيك موجه في هذه العملية بعد.")
    durable = feed.get("durable_evidence")
    if isinstance(durable, Mapping):
        reason = {
            "first_record": "أول سجل دائم",
            "graceful_shutdown": "إيقاف مخطط موثق للعملية السابقة",
            "ungraceful_end_host_crash_or_deploy":
                "انتهاء غير مخطط للعملية السابقة (إعادة مضيف أو انهيار "
                "أو نشر خارجي، لا يفصل بينها من داخل العملية)",
        }.get(str(durable.get("restart_reason") or ""))
        if reason:
            lines.append(
                f"إعادة تشغيل العملية: {reason} · بدء الحالية "
                f"{_feed_time((durable.get('current_process') or {}).get('started_at') if isinstance(durable.get('current_process'), Mapping) else None)}.")
        prev = durable.get("previous_snapshot")
        if isinstance(prev, Mapping) and prev.get("degraded_symbols"):
            lines.append(
                "دليل تدهور العملية السابقة محفوظ: رموز متدهورة "
                + _feed_names(prev.get("degraded_symbols"),
                              cap=name_cap, char_budget=name_budget)
                + f" · آخر لقطة {_feed_time(durable.get('previous_snapshot_at'))}.")
    # Hold-write settlement debt + stop-drain errors (reviewer HOLD
    # 19535 on 5b0cde21): feed_diagnostics exposing the keys is not
    # the owner face -- /ops_status renders these lines, so the debt
    # must render here, before the no-streamer early return below.
    # Owner-only, like every gap detail on this face.
    if "hold_write_debt" in feed:
        debt = feed.get("hold_write_debt")
        entries = [e for e in debt if isinstance(e, Mapping)] \
            if isinstance(debt, (list, tuple)) else []
        if not entries:
            lines.append("دين كتابة الحجز: لا شيء.")
        else:
            reason_ar = {
                "hold_write_failed_at_shutdown":
                    "فشل كتابة حجز عند الإيقاف",
                "hold_write_stuck_at_shutdown":
                    "تعلّق كتابة حجز عند الإيقاف",
            }
            lines.append(
                f"دين كتابة الحجز: {len(entries)} تسوية لم تهبط "
                "كتابتها؛ نطاقاتها محجوبة ومتدهورة حتى يهبط الحجز.")
            for entry in entries[:name_cap]:
                keys = [str(i[0]) for i in entry.get("identities") or ()
                        if isinstance(i, (list, tuple)) and i]
                records = entry.get("records")
                records_face = (f" · سجلات {records}"
                                if type(records) is int else "")
                if entry.get("durable") is True:
                    durable_face = ("دين دائم محفوظ، يسترد عند بدء "
                                    "التشغيل التالي")
                elif entry.get("persist_state") in (
                        "pending", "unknown"):
                    # A debt-write worker was still active at the
                    # declared deadline: outcome unconfirmed, not
                    # a hard storage outage. It may still land
                    # late; until then restart recovery is neither
                    # claimed nor denied.
                    durable_face = (
                        "حالة كتابة الدين غير مؤكدة: عامل الكتابة "
                        "كان ما زال نشطاً عند الموعد المعلن، فلا "
                        "يُصنّف انقطاع تخزين صلباً ولا يُدّعى "
                        "هبوطه أو عدمه؛ إن هبط متأخراً صار ديناً "
                        "دائماً يسترد عند بدء التشغيل التالي")
                else:
                    # Explicit hard-storage-outage exception: the
                    # debt write itself failed, so no durable record
                    # exists and restart survival is never claimed.
                    durable_face = (
                        "دين غير دائم: كتابة الدين نفسها فشلت "
                        "(استثناء انقطاع التخزين الصلب)؛ لا ينجو من "
                        "إعادة التشغيل ولا يُدّعى استرداده، ويبقى "
                        "مسمّى هنا وفي السجل ما دامت العملية حية")
                error = str(entry.get("error") or "")
                error_face = (f" · الخطأ {escape(error)}"
                              if _FEED_NAME_RE.match(error) else "")
                lines.append(
                    "تسوية دين: "
                    + reason_ar.get(str(entry.get("reason") or ""),
                                    "سبب غير مسمّى")
                    + f" · {_feed_names(keys, cap=name_cap, char_budget=name_budget)}"
                    + records_face + error_face
                    + f" · {_feed_time(entry.get('settled_at'))}"
                    + f" · {durable_face}.")
            if len(entries) > name_cap:
                lines.append(
                    f"تسويات دين أخرى: {len(entries) - name_cap} "
                    "(عددها معلن، تفاصيلها في تشخيص المالك الخام).")
    if "stop_drain_errors" in feed:
        drain = feed.get("stop_drain_errors")
        names = [str(n) for n in drain
                 if isinstance(n, str) and 0 < len(n) <= 120
                 and all(c.isalnum() or c in "_:.-" for c in n)] \
            if isinstance(drain, (list, tuple)) else []
        if not names:
            lines.append("أخطاء تصريف الإيقاف: لا شيء.")
        else:
            shown = ", ".join(escape(n) for n in names[:name_cap])
            rest = (f" و{len(names) - name_cap} أخرى"
                    if len(names) > name_cap else "")
            lines.append(
                f"أخطاء تصريف الإيقاف: {len(names)} ({shown}{rest}).")
    if feed.get("stop_checkpoint_thread_stuck") is True:
        lines.append(
            "إيقاف غير مكتمل: خيط نقاط التقدم عالق بعد مهلة الضم؛ "
            "لم تُحرَّر عقود الملكية تحته (تنتهي بمهلتها) وقد يلتزم "
            "عمله الجاري بعد عودة الإيقاف.")
    # Event-log writer (reviewer HOLD 19633 on 3db9f883): report()
    # collecting last_write_error is not the owner face -- render it
    # here, bounded, before the no-streamer early return. Error type
    # name only (name-regex), counters via _number_face, scope lists
    # capped with declared remainders; raw messages never render.
    streamer = feed.get("streamer")
    shadow = streamer.get("event_log_shadow") \
        if isinstance(streamer, Mapping) else None
    if isinstance(shadow, Mapping):
        def _count(key):
            value = shadow.get(key)
            return _number_face(value) if type(value) is int \
                else "غير متاح"
        error = str(shadow.get("last_write_error") or "")
        error_face = escape(error) if _FEED_NAME_RE.match(error) \
            else "لا خطأ كتابة مسجل"
        degraded_scopes = shadow.get("degraded_scopes")
        scopes_face = _feed_names(
            degraded_scopes, cap=name_cap, char_budget=name_budget) \
            if isinstance(degraded_scopes, (list, tuple)) \
            and degraded_scopes else "لا شيء"
        chain = shadow.get("chain_problems")
        gaps = shadow.get("open_gaps")
        lines.append(
            "كاتب سجل الأحداث: "
            + ("مفعّل" if shadow.get("enabled") else "غير مفعّل")
            + f" · مكتوب {_count('written')} · منتظر {_count('queued')}"
            + f" · محتجزة بعد فشل {_count('pending_retained')}"
            + f" · إخفاقات كتابة {_count('write_failures')}"
            + f" · آخر خطأ كتابة {error_face}"
            + f" · مرفوض خارج الترتيب {_count('out_of_order_rejected')}"
            + f" · تعارضات {_count('conflicts')}"
            + f" · مسقط فائض {_count('overflow_dropped')}"
            + (" · حد الاحتفاظ مانع" if shadow.get("retention_blocked")
               else "")
            + f" · نطاقات متدهورة {scopes_face}"
            + f" · مشاكل سلسلة {len(chain) if isinstance(chain, Mapping) else 'غير متاح'}"
            + f" · فجوات مفتوحة {len(gaps) if isinstance(gaps, Mapping) else 'غير متاح'}.")
        # Chain-verification transparency (reviewer 19940): an empty
        # chain_problems before the first background cycle completes
        # -- or mid-cycle -- must never read as "healthy".  Render
        # pending, per-scope progress and last completion age,
        # bounded by the same name cap with a declared remainder.
        verification = shadow.get("chain_verification")
        if not isinstance(verification, Mapping):
            lines.append(
                "تحقق سلسلة سجل الأحداث: غير متاح في هذا التقرير؛ "
                "لا يُستنتج منه أن السلسلة سليمة.")
        else:
            pending = verification.get("pending")
            pending_face = ("جارٍ الآن" if pending is True
                            else "لا تحقق جارٍ الآن"
                            if pending is False else "غير متاح")
            through = verification.get("through_batch_seq")
            ages = verification.get("cycle_complete_age_seconds")
            anchored = verification.get("tail_anchored")
            through = through if isinstance(through, Mapping) else {}
            ages = ages if isinstance(ages, Mapping) else {}
            anchored = anchored if isinstance(anchored, Mapping) else {}
            scopes = sorted({str(k) for k in through}
                            | {str(k) for k in ages}
                            | {str(k) for k in anchored})
            entries = []
            for scope in scopes[:name_cap]:
                scope_face = escape(scope) \
                    if _FEED_NAME_RE.match(scope) else "نطاق غير مسمّى"
                seq = through.get(scope)
                seq_face = _number_face(seq) if type(seq) is int \
                    else "غير متاح"
                age = ages.get(scope)
                age_face = (f"آخر اكتمال قبل {_seconds_face(age)} ثانية"
                            if isinstance(age, (int, float))
                            and not isinstance(age, bool)
                            else "لم يكتمل تحقق كامل بعد")
                # Tail anchor state from the last completed cycle;
                # anything but an explicit bool is unavailable,
                # never assumed anchored.
                anchor_state = anchored.get(scope)
                anchor_face = ("الذيل مرسو" if anchor_state is True
                               else "الذيل غير مرسو"
                               if anchor_state is False
                               else "حالة مرساة الذيل غير متاحة بعد")
                entries.append(
                    f"{scope_face} حتى دفعة {seq_face} "
                    f"({age_face} · {anchor_face})")
            if not entries:
                progress_face = (f"{len(scopes)} نطاقاً" if scopes
                                 else "لا نطاقات تحقق بعد")
            else:
                progress_face = "؛ ".join(entries)
                if len(scopes) > len(entries):
                    progress_face += \
                        f"؛ و{len(scopes) - len(entries)} نطاقاً آخر"
            refills = verification.get("out_of_order_batches")
            refill_count = sum(
                len(v) for v in refills.values()
                if isinstance(v, (list, tuple))) \
                if isinstance(refills, Mapping) else 0
            lines.append(
                f"تحقق سلسلة سجل الأحداث: {pending_face}"
                f" · التقدم {progress_face}"
                + (f" · دفعات إعادة ملء متأخرة {refill_count}"
                   if refill_count else "")
                + ".")
        # Named chain problems (anchor verification 2027-01-01):
        # the writer line's scope count alone never named an anchor
        # problem.  Anchor problems sort first so the name cap can
        # never hide one behind batch problems; remainders at both
        # levels are declared, never dropped silently.
        if isinstance(chain, Mapping) and chain:
            def _problems_of(value):
                return [str(p) for p in value] \
                    if isinstance(value, (list, tuple)) else [str(value)]

            problem_scopes = sorted(
                ((str(k), _problems_of(v)) for k, v in chain.items()),
                key=lambda item: (
                    not any(_is_anchor_code(p) for p in item[1]),
                    item[0]))
            total_problems = sum(
                len(problems) for _, problems in problem_scopes)
            shown_scopes = problem_scopes[:name_cap] \
                if name_cap > 0 else []
            if not shown_scopes:
                lines.append(
                    f"مشاكل سلسلة سجل الأحداث: {total_problems} مشكلة "
                    f"في {len(problem_scopes)} نطاقاً؛ أسماؤها "
                    "مختصرة لحد العرض الحالي (عددها معلن).")
            else:
                scope_faces = []
                for scope, scope_problems in shown_scopes:
                    scope_face = escape(scope) \
                        if _FEED_NAME_RE.match(scope) \
                        else "نطاق غير مسمّى"
                    problems = sorted(
                        scope_problems,
                        key=lambda p: not _is_anchor_code(p))
                    shown = problems[:name_cap]
                    face = "، ".join(_code_face(p) for p in shown)
                    if len(problems) > len(shown):
                        face += f" و{len(problems) - len(shown)} أخرى"
                    scope_faces.append(f"{scope_face}: {face}")
                remainder = (
                    f"؛ و{len(problem_scopes) - len(shown_scopes)} "
                    "نطاقاً آخر (عددها معلن)"
                    if len(problem_scopes) > len(shown_scopes) else "")
                lines.append(
                    "مشاكل سلسلة سجل الأحداث مسماة: "
                    + "؛ ".join(scope_faces) + remainder + ".")
    # Evaluation-checkpoint outcomes (phase 2): feed_diagnostics
    # collects the named per-key outcome -- including anchor blocks
    # (tail_anchor_missing / unanchored_* / anchored_*) -- but the
    # owner face never read it, so a blocked key was invisible here.
    # Blocked outcomes render named by key and reason, anchor blocks
    # first, bounded by the same name cap with a declared remainder;
    # advanced/recorded/awaiting outcomes are counted, not listed.
    checkpoints = feed.get("evaluation_checkpoints")
    if not isinstance(checkpoints, Mapping):
        lines.append(
            "نقاط تقدم التقييم: غير متاحة في هذا التقرير؛ "
            "لا يُستنتج منها غياب حجب.")
    elif not checkpoints:
        lines.append("نقاط تقدم التقييم المحجوبة: لا شيء مسجل بعد.")
    else:
        def _checkpoint_blocked(outcome: str) -> bool:
            head = outcome.split(":", 1)[0]
            return head not in ("advanced", "already_recorded",
                                "awaiting_batch")

        blocked = sorted(
            ((str(k), str(v)) for k, v in checkpoints.items()
             if _checkpoint_blocked(str(v))),
            key=lambda item: (not _is_anchor_code(item[1]), item[0]))
        if not blocked:
            lines.append(
                "نقاط تقدم التقييم المحجوبة: لا شيء "
                f"({len(checkpoints)} مفتاحاً متقدماً أو منتظراً).")
        elif name_cap <= 0:
            lines.append(
                f"نقاط تقدم التقييم المحجوبة: {len(blocked)} مفتاحاً؛ "
                "أسماؤها مختصرة لحد العرض الحالي (عددها معلن).")
        else:
            faces = []
            for key, outcome in blocked[:name_cap]:
                key_face = escape(key) \
                    if _FEED_NAME_RE.match(key) else "مفتاح غير مسمّى"
                faces.append(f"{key_face}: {_code_face(outcome)}")
            remainder = (
                f"؛ و{len(blocked) - len(faces)} مفتاحاً محجوباً آخر "
                "(عددها معلن)"
                if len(blocked) > len(faces) else "")
            lines.append(
                "نقاط تقدم التقييم المحجوبة مسماة: "
                + "؛ ".join(faces) + remainder + ".")
    clients = streamer.get("clients") if isinstance(streamer, Mapping) else None
    if not clients:
        lines.append("اتصال WS وإثبات الاشتراك وملء REST: غير متاح "
                     "(لا مصدر بث مربوط بهذه العملية).")
        return lines
    markets = {str(c.get("market")) for c in clients if isinstance(c, Mapping)}
    if any(str(k).endswith(":Spot") for k in watched) and "Spot" not in markets:
        lines.append("رموز Spot مراقبة بلا عميل بث Spot مربوط "
                     "(بث Spot غير مفعّل أو غير متاح في هذه العملية).")
    # Bounded client count too: extra clients are declared by number,
    # never allowed to push the owner message past Telegram's limit.
    shown_clients = list(clients)[:max_clients]
    hidden_clients = len(clients) - len(shown_clients)
    for client in shown_clients:
        if not isinstance(client, Mapping):
            lines.append("عميل بث: حالته غير متاحة.")
            continue
        market = str(client.get("market") or "")
        market_face = escape(market) if _FEED_NAME_RE.match(market) else "غير متاح"
        if client.get("connected"):
            ws_face = f"متصل منذ {_feed_time(client.get('connected_at'))}"
        elif client.get("connected_at") is not None:
            ws_face = ("غير متصل؛ آخر اتصال ناجح "
                       f"{_feed_time(client.get('connected_at'))}")
        else:
            ws_face = "غير متصل؛ لا اتصال ناجح مسجل في هذه العملية"
        if not client.get("connected"):
            attempts = client.get("reconnect_attempts")
            down = client.get("disconnected_seconds")
            if type(attempts) is int and attempts > 0:
                ws_face += f"؛ محاولات إعادة اتصال فاشلة متتالية {attempts}"
            if isinstance(down, (int, float)) \
                    and not isinstance(down, bool):
                ws_face += f"؛ منقطع منذ {_seconds_face(down)} ثانية"
        last_ws_error = client.get("last_ws_error")
        if isinstance(last_ws_error, Mapping):
            ws_face += (f"؛ آخر خطأ اتصال: {_feed_error_face(last_ws_error)} · "
                        f"{_feed_time(last_ws_error.get('at'))}")
        else:
            ws_face += "؛ لا خطأ اتصال مسجل في هذه العملية"
        lines.append(f"بث {market_face}: اتصال WS {ws_face}.")
        desired = client.get("desired_symbols") or []
        verified = client.get("verified_symbols") or []
        pending = client.get("pending_subscribe") or []
        if not desired:
            proof_face = "لا رموز مرغوبة أصلاً (مجموعة الاشتراك فارغة)"
        elif pending:
            proof_face = f"غير مثبت لـ {_feed_names(pending, cap=name_cap, char_budget=name_budget)}"
        elif set(verified) >= set(desired):
            proof_face = "مثبت كاملاً برد المنصة أو بتيك حي"
        else:
            proof_face = "غير مثبت (لا دليل قبول مسجل)"
        rejection = client.get("last_subscription_rejection")
        if isinstance(rejection, Mapping):
            venue_code = rejection.get("venue_code")
            code_face = (f"رمز المنصة {_number_face(venue_code)}"
                         if type(venue_code) is int else "رمز المنصة غير متاح")
            proof_face += (f"؛ آخر رفض اشتراك: {code_face} لـ "
                           f"{_feed_names(rejection.get('symbols'), cap=name_cap, char_budget=name_budget)} · "
                           f"{_feed_time(rejection.get('at'))}")
        lines.append(
            f"اشتراك {market_face}: مرغوبة {len(desired)} "
            f"({_feed_names(desired, cap=name_cap, char_budget=name_budget)}) · مثبتة {len(verified)} "
            f"({_feed_names(verified, cap=name_cap, char_budget=name_budget)}) · معلقة {len(pending)}؛ "
            f"إثبات الاشتراك: {proof_face}.")
        last_backfill = client.get("last_backfill")
        running = client.get("backfill_running") or []
        failures = client.get("backfill_failures") or {}
        failure_face = ""
        if isinstance(failures, Mapping) and failures:
            entries = [f"{escape(str(sym))} ×{_number_face(count)}"
                       for sym, count in failures.items()
                       if _FEED_NAME_RE.match(str(sym))
                       and type(count) is int]
            shown_entries, entry_size = [], 0
            for entry in entries:
                if len(shown_entries) >= name_cap:
                    break
                extra = len(entry) + (2 if shown_entries else 0)
                remaining = len(entries) - len(shown_entries) - 1
                reserve = len(f" و{remaining} أخرى") if remaining else 0
                if shown_entries and entry_size + extra + reserve > name_budget:
                    break
                shown_entries.append(entry)
                entry_size += extra
            if shown_entries:
                failure_face = (" · إخفاقات متتالية: "
                                + "، ".join(shown_entries))
                if len(entries) > len(shown_entries):
                    failure_face += f" و{len(entries) - len(shown_entries)} أخرى"
            elif entries:
                failure_face = f" · إخفاقات متتالية: {len(entries)} أخرى"
        if isinstance(last_backfill, Mapping):
            outcome = last_backfill.get("outcome")
            outcome_face = {"success": "نجاح", "failure": "فشل"}.get(
                str(outcome), "نتيجة غير متاحة")
            symbol = str(last_backfill.get("symbol") or "")
            symbol_face = escape(symbol) if _FEED_NAME_RE.match(symbol) else "غير متاح"
            detail = (f" · {_feed_error_face(last_backfill)}"
                      if outcome == "failure" else "")
            lines.append(
                f"آخر ملء REST ({market_face}): {outcome_face} لـ {symbol_face}"
                f"{detail} · {_feed_time(last_backfill.get('at'))}"
                + (f" · جارٍ الآن لـ {_feed_names(running, cap=name_cap, char_budget=name_budget)}" if running else "")
                + f"{failure_face}.")
        else:
            lines.append(
                f"آخر ملء REST ({market_face}): لا ملء مسجل في هذه العملية"
                + (f" · جارٍ الآن لـ {_feed_names(running, cap=name_cap, char_budget=name_budget)}" if running else "")
                + f"{failure_face}.")
        # Watermark distance: how far each degraded/running symbol's
        # proven cursor trails the newest live agg id seen. This is
        # the number that says whether recovery is catching up; it
        # lives only on this owner face, never on the public /ready.
        # Recovery distance is judged on the transport mark; the
        # capped "watermarks" are the durable evaluated mark.
        watermarks = client.get("transport_watermarks") or client.get(
            "watermarks")
        heads = client.get("observed_heads")
        if isinstance(watermarks, Mapping) and isinstance(heads, Mapping):
            distance_entries = []
            for sym in sorted(set(watermarks) & set(heads)):
                mark, head = watermarks.get(sym), heads.get(sym)
                if (type(mark) is int and type(head) is int
                        and head > mark
                        and _FEED_NAME_RE.match(str(sym))):
                    distance_entries.append(
                        f"{escape(str(sym))} {_number_face(head - mark)}")
            if distance_entries:
                shown = distance_entries[:name_cap] if name_cap else distance_entries[:1]
                line = (f"مسافة الاسترداد ({market_face}): "
                        + "، ".join(shown)
                        + " معرّفاً خلف الرأس الحي")
                if len(distance_entries) > len(shown):
                    line += f" و{len(distance_entries) - len(shown)} أخرى"
                lines.append(line + ".")
        unrecovered = client.get("last_unrecovered_gap")
        if isinstance(unrecovered, Mapping):
            # Declared, never hidden: the gap was not recovered, the
            # watermark was reset to the newest live tick seen, and
            # evaluation resumed from live ticks only. Symbol, time
            # and failure type/code only -- every face here is bounded
            # like the backfill line above, so the 4096 bound holds.
            gap_symbol = str(unrecovered.get("symbol") or "")
            gap_symbol_face = (escape(gap_symbol)
                               if _FEED_NAME_RE.match(gap_symbol)
                               else "غير متاح")
            lines.append(
                f"آخر فجوة بث غير مستردة ({market_face}): {gap_symbol_face} · "
                f"أُعلنت غير مستردة {_feed_time(unrecovered.get('at'))} · "
                f"السبب {_feed_error_face(unrecovered)}؛ استؤنف التقييم من "
                "التيكات الحية بعدها دون تقييم رجعي داخل الفجوة "
                "ودون ادعاء استرداد.")
        total_failures = client.get("resync_total_failures") or {}
        if isinstance(total_failures, Mapping) and total_failures:
            entries = [f"{escape(str(sym))} ×{_number_face(count)}"
                       for sym, count in total_failures.items()
                       if _FEED_NAME_RE.match(str(sym))
                       and type(count) is int]
            if entries:
                lines.append(
                    f"إخفاقات استرداد متراكمة في الحلقة ({market_face}): "
                    + "، ".join(entries[:name_cap] if name_cap else entries[:1])
                    + ".")
    if hidden_clients:
        lines.append(f"عملاء بث آخرون: {hidden_clients} "
                     "(لا تُعرض تفاصيلهم هنا منعاً لتجاوز حد تيليجرام؛ "
                     "عددهم معلن).")
    return lines


def owner_operations_text(session, *, now: Optional[datetime] = None,
                          page: int = 1, per_page: int = 20,
                          latest_quote=None, feed_diagnosis=None) -> str:
    now = now or datetime.now(timezone.utc)
    all_rows = channel_projection_rows(session)
    channel_lines = []
    if not all_rows:
        channel_lines.append("لا قنوات مرتبطة بعد.")
    for row in all_rows:
        parts = [f"قناة «{_title_face(row['title'])}»: وصل {_number_face(row['sent'])}"]
        if row["pending"] or row["retry"] or row["processing"]:
            parts.append("قيد التسليم " + _number_face(
                row['pending'] + row['retry'] + row['processing']))
        if row["failed"]:
            parts.append(f"تعذر نهائياً {_number_face(row['failed'])}")
        if row.get("failed_retryable"):
            parts.append(
                f"فشل قابل لإعادة المحاولة {_number_face(row['failed_retryable'])}")
        parts.append(f"إحالات متعايشة {_number_face(row['coexisting_references'])}")
        channel_lines.append(" · ".join(parts))
    usage = provider_usage_summary(session)
    scope = usage["scope_batches"]
    if scope == 0:
        provider_line = f"قياس المزود: {usage['unavailable_reason']}."
    elif usage["complete"]:
        currency = escape(str(usage["currency"] or "")[:12])
        provider_line = (f"قياس المزود في أحدث {_number_face(scope)} دفعة تدقيق: {_number_face(usage['provider_calls'])} استدعاء · "
                         f"{_number_face(usage['provider_tokens'])} رمز · الكلفة {_number_face(usage['cost'])} {currency}.".replace(" .", "."))
    else:
        partial_bits = []
        labels = {"provider_calls": "استدعاء", "provider_tokens": "رمز", "provider_cost": "كلفة"}
        for field, info in usage["partial"].items():
            partial_bits.append(f"{labels[field]} مقاس جزئياً {_number_face(info['sum'])} في "
                                f"{_number_face(info['measured_batches'])} من {_number_face(scope)} دفعة")
        for currency, info in usage.get("partial_cost_by_currency", {}).items():
            partial_bits.append(f"كلفة مقاسة جزئياً {_number_face(info['sum'])} "
                                f"{escape(str(currency)[:12])} في "
                                f"{_number_face(info['measured_batches'])} من {_number_face(scope)} دفعة")
        if len(partial_bits) > 4:
            hidden = len(partial_bits) - 4
            partial_bits = partial_bits[:4] + [f"و{hidden} قياساً جزئياً آخر"]
        detail = " · ".join(partial_bits) if partial_bits else "لا قياس مكتمل"
        provider_line = (f"قياس المزود في أحدث {_number_face(scope)} دفعة تدقيق: {detail}؛ "
                         f"لا مجموع كامل ({usage['unavailable_reason']}).")
    # Whole-face bound (Telegram 4096): the channel page budget is
    # exactly what remains after the measured fixed tail — NO floor.
    # The old max(260, channel_budget) floor let a compressed tail
    # larger than text_budget-150-260 push the whole face past 4096
    # again (reviewer case 2026-12-26).  3750 leaves room for the
    # appended handler-failure line (capped at ~240) and the
    # periodic-summary wrapper.  Degradation is declared, in order:
    # feed lists compact with declared remainders; if the tail still
    # leaves no room for even one channel line, channel detail is
    # omitted from this face with its count declared (never silently,
    # never deleted from the record); provider/latest-price detail
    # then compress to declared short forms; a final hard cap with a
    # declared marker makes exceeding the budget impossible in any
    # case, while the critical diagnosis layers (watched/degraded/
    # blind/tick age + WS/subscription/backfill of the shown client,
    # hidden clients counted) survive every realistic compression
    # because every numeric/name face inside them is bounded.
    text_budget = 3750
    latest_line = _latest_stream_price_line(latest_quote, now)
    feed_lines = []
    tail: list[str] = []
    channel_budget = 0
    for name_cap, name_budget, max_clients in (
            (4, 120, 4), (2, 64, 2), (1, 44, 2), (0, 0, 2), (0, 0, 1)):
        feed_lines = feed_diagnosis_lines(
            feed_diagnosis, name_cap=name_cap, name_budget=name_budget,
            max_clients=max_clients)
        tail = [provider_line, latest_line,
                *feed_lines, f"آخر قراءة {_aden(now)}."]
        tail_size = sum(len(line) + 1 for line in tail)
        # Reserve: header, next-page line, joining newlines.
        channel_budget = text_budget - tail_size - 150
        if channel_budget >= 320:
            break
    if channel_budget >= 320:
        packed = _pack_lines(
            channel_lines, budget=min(2800, channel_budget))
        pages = len(packed)
        page = min(max(1, page), pages)
        lines = [f"<b>حالة التشغيل والإسقاط</b> — صفحة {page} من {pages}"] \
            + packed[page - 1]
        lines.extend(tail)
        if page < pages:
            lines.append(f"الصفحة التالية: /ops_status {page + 1}")
    else:
        # Declared omission: the diagnosis tail owns the face; the
        # channel count stays named and nothing is deleted.
        lines = ["<b>حالة التشغيل والإسقاط</b> — صفحة 1 من 1",
                 f"قنوات الإسقاط: {_number_face(len(all_rows))} قناة؛ "
                 "حُذفت تفاصيلها من هذه الواجهة مؤقتاً لضغط تشخيص "
                 "البث ضمن حد تيليجرام (حذف معلن من العرض فقط، "
                 "لا من السجل)."]
        lines.extend(tail)
    text = "\n".join(lines)
    if len(text) > text_budget:
        # Declared compression of the non-critical tail detail; the
        # diagnosis layers are re-rendered at maximum compression.
        feed_lines = feed_diagnosis_lines(
            feed_diagnosis, name_cap=0, name_budget=0, max_clients=1)
        lines = ["<b>حالة التشغيل والإسقاط</b> — صفحة 1 من 1",
                 f"قنوات الإسقاط: {_number_face(len(all_rows))} قناة؛ "
                 "حُذفت تفاصيلها من هذه الواجهة مؤقتاً لضغط تشخيص "
                 "البث ضمن حد تيليجرام (حذف معلن من العرض فقط، "
                 "لا من السجل).",
                 "قياس المزود: مختصر لحد تيليجرام؛ تفاصيله محذوفة من "
                 "هذه الواجهة (حذف معلن).",
                 "آخر سعر بث: مختصر لحد تيليجرام؛ تفاصيله محذوفة من "
                 "هذه الواجهة (حذف معلن).",
                 *feed_lines, f"آخر قراءة {_aden(now)}."]
        text = "\n".join(lines)
    if len(text) > text_budget:
        # Final hard cap, declared: unreachable once every face above
        # is bounded, but it makes exceeding 4096 impossible in ANY
        # case (e.g. a future tail line without its own bound).  The
        # cut lands after the header/diagnosis starts, never inside
        # the <b> header markup.
        marker = "\n…حُذف باقي العرض لحد تيليجرام (حذف معلن)."
        text = text[:text_budget - len(marker)] + marker
    return text


def _record_entries(session) -> list[str]:
    """Complete retrievable record entries as plain text (escaped at
    render): every event with type/time/data, failed attempts with
    reason and text, deleted predecessor notices with their text,
    tamper/absence with context.  Read-only."""
    from capitalguard.infrastructure.db.models import PublicationDelivery, RecommendationEvent
    entries: list[str] = []
    events = (session.query(RecommendationEvent)
              .order_by(RecommendationEvent.id.desc()).all())
    for event in events:
        when = _dt(event.event_timestamp)
        data = json.dumps(event.event_data, ensure_ascii=False, sort_keys=True, default=str)
        entries.append(f"حدث توصية · النوع: {event.event_type} · "
                       f"الوقت: {_aden(when) if when else 'غير مسجل'} · البيانات: {data}")
    deliveries = (session.query(PublicationDelivery)
                  .order_by(PublicationDelivery.id.desc()).all())
    by_id = {d.id: d for d in deliveries}
    for d in deliveries:
        payload = d.payload_json or {}
        when = _dt(d.created_at)
        stamp = _aden(when) if when else "غير مسجل"
        if d.operation in {"POST_EDIT_ALERT", "POST_ABSENT"}:
            entries.append(f"{'عبث ببطاقة قناة' if d.operation == 'POST_EDIT_ALERT' else 'غياب منشور مسجل'} · "
                           f"الوقت: {stamp} · السياق: {payload.get('text') or ''}")
        if payload.get("previous_live_outcome") == "deleted":
            previous = by_id.get(payload.get("previous_live_delivery_id"))
            previous_text = (previous.payload_json or {}).get("text") if previous else None
            if previous_text is None:
                previous_text = "نص السلف المحفوظ مفقود من السجل — لا يُخترع"
            elif previous_text == "":
                previous_text = "نص السلف المحفوظ فارغ كما سُجل"
            entries.append(f"إشعار قناة حُذف بعد استبداله · الوقت: {stamp} · "
                           f"نص الإشعار المحذوف كما سُجل: {previous_text} · "
                           f"نص البديل: {payload.get('text') or ''}")
        if d.status == "FAILED":
            entries.append(f"محاولة تسليم فاشلة · العملية: {d.operation} · المحاولات: {d.attempts} · "
                           f"الوقت: {stamp} · سبب الفشل: {d.last_error or 'غير مسجل'} · "
                           f"النص كما سُجل: {payload.get('text') or ''}")
    # Chunk long entries so a page never truncates or breaks markup.
    chunked: list[str] = []
    for entry in entries:
        if len(entry) <= 600:
            chunked.append(entry)
        else:
            for index in range(0, len(entry), 600):
                chunked.append(entry[index:index + 600] + (" …(يتبع)" if index + 600 < len(entry) else ""))
    return chunked


def owner_record_text(session, *, page: int = 1, per_page: int = 4) -> str:
    """Admin sees the whole internal record, page by page, complete
    and retrievable.  Read-only — nothing is deleted by viewing."""
    entries = _record_entries(session)
    pages = max(1, (len(entries) + per_page - 1) // per_page)
    page = min(max(1, page), pages)
    lines = [f"<b>السجل الداخلي الكامل</b> (قراءة فقط، لا يُحذف منه شيء) — صفحة {page} من {pages}"]
    if not entries:
        lines.append("لا أحداث ولا محاولات مسجلة بعد.")
    for entry in entries[(page - 1) * per_page: page * per_page]:
        lines.append(escape(entry))
    if page < pages:
        lines.append(f"الصفحة التالية: /owner_record {page + 1}")
    return "\n".join(lines)


def analyst_delivery_pages(session, *, analyst_id: int) -> int:
    """Delivery page count under the same size-aware packing, so a
    combined command can share one page model with its link list."""
    rows = channel_projection_rows(session, analyst_id=analyst_id)
    lines = []
    for row in rows:
        parts = [f"قناة «{_title_face(row['title'])}»: وصل {row['sent']}"]
        if row["pending"] or row["retry"] or row["processing"]:
            parts.append(f"قيد التسليم {row['pending'] + row['retry'] + row['processing']}")
        if row["failed"]:
            parts.append(f"تعذر نهائياً {row['failed']} — راجع حالة التسليم في سجل التوصية")
        lines.append(" · ".join(parts))
    return len(_pack_lines(lines, budget=2800)) if lines else 1


def analyst_delivery_text(session, *, analyst_id: int, page: int = 1,
                          per_page: int = 20) -> str:
    """An analyst-owner sees his channels' delivery, his alarms and his
    correction path — never his followers' trades or their data.
    Bounded page; titles escaped like every other surface."""
    all_rows = channel_projection_rows(session, analyst_id=analyst_id)
    channel_lines = []
    if not all_rows:
        channel_lines.append("لا قنوات مرتبطة بحسابك بعد؛ اربط قناتك من /link_channel.")
    for row in all_rows:
        parts = [f"قناة «{_title_face(row['title'])}»: وصل {row['sent']}"]
        if row["pending"] or row["retry"] or row["processing"]:
            parts.append(f"قيد التسليم {row['pending'] + row['retry'] + row['processing']}")
        if row["failed"]:
            parts.append(f"تعذر نهائياً {row['failed']} — راجع حالة التسليم في سجل التوصية")
        channel_lines.append(" · ".join(parts))
    packed = _pack_lines(channel_lines, budget=2800)
    pages = len(packed)
    page = min(max(1, page), pages)
    lines = [f"<b>تسليم قنواتك</b> — صفحة {page} من {pages}"] + packed[page - 1]
    if page < pages:
        lines.append(f"الصفحة التالية: /channels {page + 1}")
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


_MODULE_STARTED_AT = datetime.now(timezone.utc)
_price_stream_age_provider: Optional[Callable[[], Optional[float]]] = None
_guard_age_provider: Optional[Callable[[], Optional[float]]] = None
_health_provider: Optional[Callable[[], Mapping]] = None
_health_wired_at: Optional[datetime] = None
_outbox_waker: Optional[Callable[[], None]] = None


def set_health_providers(*, price_stream_age=None, guard_age=None, health=None) -> None:
    """Wired at boot from the live AlertService: one governing health
    source with separate stream/guard evidence.  Absent = honestly
    unknown past the bound, never silence and never fabricated."""
    global _price_stream_age_provider, _guard_age_provider, _health_provider, _health_wired_at
    if price_stream_age is not None:
        _price_stream_age_provider = price_stream_age
    if guard_age is not None:
        _guard_age_provider = guard_age
    if health is not None:
        _health_provider = health
    _health_wired_at = datetime.now(timezone.utc)


def set_outbox_waker(waker) -> None:
    """Live outbox worker wake, called after the sweep transaction
    commits so a first alarm is picked up now, not at reconciliation."""
    global _outbox_waker
    _outbox_waker = waker


def wake_outbox() -> bool:
    if _outbox_waker is None:
        return False
    try:
        _outbox_waker()
        return True
    except Exception as exc:
        log.warning("owner ops outbox wake failed: %s", type(exc).__name__)
        return False


# --- owner acceptance drill: designed, reversible failure injection ---
# G live acceptance injects a bound-crossing failure and a stuck oldest
# queue item.  Drill rows are real outbox rows past their path bound, so
# the real sweep/classify/group/deliver pipeline alarms on them; they are
# never due for delivery (next attempt 30 days out, synthetic destination
# that is not a channel), carry no recommendation or financial data, are
# labelled a drill in the alarm, expire within the hour (the sweep
# deletes expired drill rows), and cleanup removes them on demand.  The
# alarm rows themselves stay as the record, marked as drill.
DRILL_LABEL_AR = "🧪 تمرين قبول مصمم — ليس عطلاً حقيقياً"
DRILL_CHANNEL_ID = -100999000111  # synthetic, not a real channel
DRILL_TTL_SECONDS = 3600.0
DRILL_KINDS = ("accumulated", "stuck", "price_stream", "cleanup")


def _drill_rows(session):
    from capitalguard.infrastructure.db.models import PublicationDelivery
    return [r for r in (session.query(PublicationDelivery)
                        .filter(PublicationDelivery.idempotency_key.like("ops-drill:%"))
                        .all())
            if (r.payload_json or {}).get("ops_drill_row")]


def cleanup_drill(session) -> int:
    """Remove injected drill rows; alarm record rows are never deleted.

    Rows addressed to the synthetic drill destination are removed too:
    a delivery derived from a drill row before the outbox learned to
    refuse drill sources (live 2026-12-26: a REPLACE row to
    DRILL_CHANNEL_ID) is drill residue, not a real delivery, and must
    not survive cleanup as a fake failure. Alarm records go to the
    owner, never to the drill destination, so they stay."""
    from capitalguard.infrastructure.db.models import PublicationDelivery
    rows = _drill_rows(session)
    seen = {row.id for row in rows}
    rows += [row for row in (session.query(PublicationDelivery)
                             .filter(PublicationDelivery.telegram_channel_id
                                     == DRILL_CHANNEL_ID).all())
             if row.id not in seen]
    for row in rows:
        session.delete(row)
    session.flush()
    return len(rows)


def inject_drill(session, kind: str, *, now: Optional[datetime] = None,
                 admin_id: Optional[int] = None) -> dict:
    """Inject one designed G failure for owner acceptance.

    accumulated/stuck insert a real bound-crossing outbox row for the
    next sweep; price_stream enqueues the health incident directly (no
    row can represent a stream).  Prior drill rows are replaced first.
    """
    from capitalguard.infrastructure.db.models import PublicationDelivery
    now = now or datetime.now(timezone.utc)
    admin_id = admin_id or _admin_id()
    if kind not in DRILL_KINDS:
        return {"ok": False, "reason": "unknown_kind"}
    if not admin_id:
        return {"ok": False, "reason": "no_admin"}
    cleaned = cleanup_drill(session)
    if kind == "cleanup":
        return {"ok": True, "kind": kind, "cleaned": cleaned}
    if kind == "price_stream":
        incidents = health_incidents(
            price_stream_age_seconds=PRICE_STREAM_BOUND_SECONDS + 60,
            price_stream_state="drill",
            price_stream_episode_id=f"drill-{int(now.timestamp())}", now=now)
        incidents = [_dc_replace(i, drill=True) for i in incidents]
        result = enqueue_incidents(session, incidents, now=now, admin_id=admin_id)
        return {"ok": True, "kind": kind, "cleaned": cleaned, "enqueue": result}
    expires = (now + timedelta(seconds=DRILL_TTL_SECONDS)).isoformat()
    if kind == "accumulated":
        # Card edit failing past its 10-minute bound, progress recorded
        # (attempts/updated) so it is accumulated, never stuck.
        start = now - timedelta(seconds=EDIT_BOUND_SECONDS + 1)
        row = PublicationDelivery(
            recommendation_id=None, user_trade_id=None,
            telegram_channel_id=DRILL_CHANNEL_ID, operation="UPDATE",
            status="RETRY", attempts=1,
            idempotency_key=f"ops-drill:accumulated:{int(now.timestamp())}",
            payload_json={"ops_drill_row": True, "ops_drill_kind": kind,
                          "ops_drill_expires_at": expires,
                          "first_failed_at": start.isoformat()},
            next_attempt_at=now + timedelta(days=30),
            created_at=start, updated_at=now)
    else:  # stuck: oldest queued, past publish bound, no progress
        start = now - timedelta(seconds=PUBLISH_BOUND_SECONDS + 180)
        row = PublicationDelivery(
            recommendation_id=None, user_trade_id=None,
            telegram_channel_id=DRILL_CHANNEL_ID, operation="REPLY",
            status="PENDING", attempts=0,
            idempotency_key=f"ops-drill:stuck:{int(now.timestamp())}",
            payload_json={"ops_drill_row": True, "ops_drill_kind": kind,
                          "ops_drill_expires_at": expires},
            next_attempt_at=now + timedelta(days=30),
            created_at=start, updated_at=start)
    session.add(row)
    session.flush()
    return {"ok": True, "kind": kind, "cleaned": cleaned, "row_id": row.id}


def sweep(session, *, now: Optional[datetime] = None, admin_id: Optional[int] = None,
          price_stream_age_seconds=None, guard_age_seconds=None,
          price_stream_state=None, guard_state=None,
          price_stream_episode_id=None, guard_episode_id=None) -> dict:
    """One ops sweep over the durable outbox + health signals.

    Active rows only: terminal/superseded history never consumes the
    scan window.  Distinct facts (per delivery, per destination queue)
    stay distinct; exhaustion/tamper/absence already alarmed on their
    direct durable path are not alarmed a second time here."""
    from capitalguard.infrastructure.db.models import PublicationDelivery
    now = now or datetime.now(timezone.utc)
    from sqlalchemy import or_ as _or
    rows = (session.query(PublicationDelivery)
            .filter(PublicationDelivery.status.in_(("PENDING", "RETRY", "PROCESSING", "FAILED")),
                    PublicationDelivery.operation != "DELIVERY_ALERT",
                    _or(PublicationDelivery.last_error.is_(None),
                        PublicationDelivery.last_error.notin_(tuple(_SUPERSEDED))))
            .order_by(PublicationDelivery.created_at).all())
    # Expired acceptance-drill rows remove themselves: a forgotten drill
    # never lingers as a fake failure (its alarm record stays).
    live_rows = []
    for r in rows:
        payload = r.payload_json or {}
        expires = _dt(payload.get("ops_drill_expires_at")) if isinstance(payload, Mapping) else None
        if payload.get("ops_drill_row") and expires is not None and expires <= now:
            session.delete(r)
        else:
            live_rows.append(r)
    rows = live_rows
    session.flush()
    titles = {}
    try:
        from capitalguard.infrastructure.db.models import Channel
        titles = {c.telegram_channel_id: c.title for c in session.query(Channel).all()}
    except Exception as exc:
        log.warning("owner ops channel titles read failed: %s", type(exc).__name__)
        titles = {}
    # Direct-path alarms already durable for these deliveries.
    direct_alarmed = set()
    for (payload,) in (session.query(PublicationDelivery.payload_json)
                       .filter(PublicationDelivery.operation == "DELIVERY_ALERT").all()):
        if isinstance(payload, Mapping) and payload.get("alarm_for_delivery_id"):
            direct_alarmed.add(payload["alarm_for_delivery_id"])
    incidents: list[Incident] = []
    for row in rows:
        if row.id in direct_alarmed:
            continue  # already alarmed directly to analyst+owner
        incident = classify_delivery(
            {**{k: getattr(row, k) for k in
                ("id", "operation", "status", "created_at", "updated_at", "next_attempt_at",
                 "attempts", "payload_json", "last_error", "telegram_channel_id")},
             "channel_title": titles.get(row.telegram_channel_id)}, now=now)
        if incident:
            incidents.append(incident)
    incidents.extend(classify_queues(
        [{**{k: getattr(r, k) for k in
             ("id", "operation", "status", "created_at", "updated_at", "next_attempt_at",
              "attempts", "payload_json", "last_error", "telegram_channel_id")},
          "channel_title": titles.get(r.telegram_channel_id)} for r in rows], now=now))
    # One governing health source, separate evidence per component.
    if price_stream_age_seconds is None and guard_age_seconds is None and _health_provider is not None:
        try:
            health = _health_provider() or {}
            price_stream_age_seconds = health.get("price_stream_age_seconds")
            price_stream_state = health.get("price_stream_state")
            guard_age_seconds = health.get("guard_age_seconds")
            guard_state = health.get("guard_state")
            price_stream_episode_id = health.get("price_stream_episode_id")
            guard_episode_id = health.get("guard_episode_id")
            # Successful reading without an age (monitor not started):
            # fall back to wired age, named unknown — never silence.
            if price_stream_age_seconds is None or guard_age_seconds is None:
                wired_age = ((now - _health_wired_at).total_seconds()
                             if _health_wired_at is not None else PRICE_STREAM_BOUND_SECONDS + 1)
                if (price_stream_age_seconds is None
                        and price_stream_state != "idle_no_symbols"):
                    price_stream_age_seconds = wired_age
                    price_stream_state = price_stream_state or "unknown"
                    price_stream_episode_id = price_stream_episode_id or "absent-age"
                if guard_age_seconds is None:
                    guard_age_seconds = wired_age
                    guard_state = guard_state or "unknown"
                    guard_episode_id = guard_episode_id or "absent-age"
        except Exception as exc:
            log.warning("owner ops health provider failed: %s", type(exc).__name__)
            wired_age = ((now - _health_wired_at).total_seconds()
                         if _health_wired_at is not None else PRICE_STREAM_BOUND_SECONDS + 1)
            price_stream_age_seconds = guard_age_seconds = wired_age
            price_stream_state = guard_state = "unknown"
    else:
        if price_stream_age_seconds is None and _price_stream_age_provider is not None:
            try:
                price_stream_age_seconds = _price_stream_age_provider()
            except Exception as exc:
                log.warning("owner ops stream age provider failed: %s", type(exc).__name__)
                price_stream_age_seconds = None
                price_stream_state = "unknown"
        if guard_age_seconds is None and _guard_age_provider is not None:
            try:
                guard_age_seconds = _guard_age_provider()
            except Exception as exc:
                log.warning("owner ops guard age provider failed: %s", type(exc).__name__)
                guard_age_seconds = None
                guard_state = "unknown"
        # Cold start / provider silence past the bound is named unknown.
        if price_stream_age_seconds is None and _health_wired_at is not None:
            wired_age = (now - _health_wired_at).total_seconds()
            if wired_age > PRICE_STREAM_BOUND_SECONDS:
                price_stream_age_seconds = wired_age
                price_stream_state = price_stream_state or "unknown_no_tick"
    if (price_stream_age_seconds is None and guard_age_seconds is None
            and _health_provider is None and _price_stream_age_provider is None
            and _guard_age_provider is None):
        # No provider wired at all: unknown past the bound, not silence.
        base = _health_wired_at or _MODULE_STARTED_AT
        wired_age = (now - base).total_seconds()
        if wired_age > PRICE_STREAM_BOUND_SECONDS:
            price_stream_age_seconds = guard_age_seconds = wired_age
            price_stream_state = guard_state = "unknown"
            price_stream_episode_id = guard_episode_id = "provider-absent"
    incidents.extend(health_incidents(price_stream_age_seconds=price_stream_age_seconds,
                                      guard_age_seconds=guard_age_seconds,
                                      price_stream_state=price_stream_state,
                                      guard_state=guard_state,
                                      price_stream_episode_id=price_stream_episode_id,
                                      guard_episode_id=guard_episode_id, now=now))
    result = enqueue_incidents(session, incidents, now=now, admin_id=admin_id)
    grouped = grouped_summaries_due(session, now=now, admin_id=admin_id)
    periodic = maybe_enqueue_periodic_summary(session, now=now, admin_id=admin_id)
    return {"incidents": result, "grouped_summaries": grouped,
            "periodic_summary": periodic, "wake_needed": True}
