"""Pure financial timeline formatting for historical replay results."""
from __future__ import annotations

import json
from datetime import datetime, timezone
import re
from html import escape
from typing import Any, Mapping, Sequence

from ..formatting.arabic_user_copy import REPLAY_EVENTS, replay_event_label, replay_event_proof_label

_LIFECYCLE_LABELS = {
    "PENDING_ORDER": "أمر معلق — لم يتفعل الدخول",
    "ENTRY_EXPIRED": "انتهت الصلاحية — لم يُملأ الأمر خلال 7 أيام من النشر",
    "ACTIVE_POSITION": "صفقة نشطة — الدخول تحقق ولم تُغلق بعد",
    "CLOSED_STOP": "صفقة مغلقة عند وقف الخسارة",
    "CLOSED_TARGETS": "صفقة مغلقة بتحقيق الأهداف",
    "CLOSED_UNVERIFIABLE": "إغلاق مالي محسوم لكن ترتيب الأحداث غير قابل للتحقق بالكامل",
}


def _value(source: Any, key: str, default: Any = None) -> Any:
    if isinstance(source, Mapping):
        return source.get(key, default)
    return getattr(source, key, default)


def _first(source: Any, keys: Sequence[str], default: Any = None) -> Any:
    for key in keys:
        value = _value(source, key)
        if value is not None and value != "":
            return value
    return default


def _text(value: Any, default: str = "—") -> str:
    if value is None or value == "":
        return default
    return escape(str(value))


def _event_time(event: Any) -> datetime | None:
    value = _first(event, ("event_timestamp", "timestamp", "occurred_at", "created_at"))
    if value is None or (isinstance(value, str) and not re.match(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}", value)):
        return None
    try:
        stamp = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return stamp.replace(tzinfo=timezone.utc) if stamp.tzinfo is None else stamp.astimezone(timezone.utc)
    except (TypeError, ValueError, OverflowError):
        return None


def _event_pnl(event: Any) -> Any:
    for key in ("pnl_pct", "net_pnl_pct", "realized_pnl_pct", "pnl"):
        value = _value(event, key)
        if value is not None:
            return value
    data = _value(event, "event_data", {}) or {}
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except (TypeError, ValueError):
            data = {}
    if isinstance(data, Mapping):
        for key in ("pnl_pct", "net_pnl_pct", "realized_pnl_pct", "pnl"):
            if data.get(key) is not None:
                return data[key]
    return None


def _event_line(event: Any) -> str:
    copy = REPLAY_EVENTS
    timestamp = _event_time(event)
    event_kind = _first(event, ("event_type", "event", "type"))
    proof = _value(event, "replay_status")
    price = _first(event, ("price", "event_price", "execution_price"))
    pnl = _event_pnl(event)
    line = f"• {_text(replay_event_label(event_kind))}"
    if timestamp is None:
        line += f" · {copy['unknownTime']}"
    else:
        line += f" · {copy['timeLabel']}: <code>{timestamp:%Y-%m-%d %H:%M:%S}</code>"
    if price is not None:
        line += f" · {copy['priceLabel']}: <code>{_text(price)}</code>"
    if pnl is not None:
        try:
            pnl_display = f"{float(pnl):+.2f}%"
        except (TypeError, ValueError):
            pnl_display = _text(pnl)
        line += f" · {copy['returnLabel']}: <code>{pnl_display}</code>"
    if proof not in (None, ""):
        line += f" · {copy['proofLabel']}: {_text(replay_event_proof_label(proof))}"
    return line


def _normalize_events(events: Any) -> list[Any]:
    if events is None:
        return []
    if isinstance(events, str):
        try:
            events = json.loads(events)
        except (TypeError, ValueError):
            return []
    if isinstance(events, Mapping):
        events = [events]
    if not isinstance(events, Sequence) or isinstance(events, (str, bytes)):
        return []
    return list(events)


def format_events_timeline(events: Any, *, empty_message: str | None = None) -> list[str]:
    normalized = _normalize_events(events)
    if not normalized:
        return [empty_message] if empty_message else []
    # A known clock comes before unknown times; order by the same UTC instant we display.
    normalized.sort(key=lambda event: _event_time(event) or datetime.max.replace(tzinfo=timezone.utc))
    return [_event_line(event) for event in normalized]


def _replay_events(replay: Mapping[str, Any]) -> Any:
    for key in ("events", "events_payload", "event_payload"):
        value = replay.get(key)
        if value not in (None, "", []):
            return value
    return None


def format_financial_replay_result(replay: Mapping[str, Any] | None, *, events: Any = None) -> list[str]:
    replay = replay or {}
    lifecycle = str(replay.get("lifecycle_status") or replay.get("lifecycle_state") or "").upper() or "UNKNOWN"
    status = str(replay.get("replay_status") or replay.get("status") or "").upper()
    if lifecycle == "PENDING_ORDER" and (replay.get("entry_expired") or str(replay.get("termination_reason") or "").upper() == "ENTRY_EXPIRED"):
        lifecycle = "ENTRY_EXPIRED"   # D29
    lines = ["<b>📊 النتيجة المالية للمحاكاة</b>", f"الحالة المالية: <code>{_text(_LIFECYCLE_LABELS.get(lifecycle, lifecycle))}</code>"]
    if status == "COMPLETED_UNVERIFIABLE":
        lines.append("المحاكاة: <code>COMPLETED_UNVERIFIABLE</code> — اكتملت مع تعذر التحقق الكامل من ترتيب بعض الأحداث اللحظية.")
        lines.append("⚠️ الإغلاق المالي حُسم، لكن تعذر التحقق الكامل من ترتيب الصفقات اللحظية داخل بعض الشموع.")
    elif status == "COMPLETED":
        lines.append("المحاكاة: اكتملت وفق الأدلة المتاحة.")
    elif status in {"PARTIAL_WINDOW", "REPLAY_PARTIAL"}:
        lines.append("المحاكاة: جزئية؛ لا توجد نتيجة تداول كاملة بسبب نقص التغطية التاريخية.")
    elif status:
        lines.append(f"حالة المحاكاة: <code>{_text(status)}</code>")
    net_pnl = next((replay[k] for k in ("net_pnl_pct", "pnl_pct", "realized_pnl_pct") if replay.get(k) is not None), None)
    if net_pnl is not None:
        try:
            value = float(net_pnl)
            marker = "💚 ربح" if value > 0 else "💔 خسارة" if value < 0 else "➖ تعادل"
            lines.append(f"النتيجة الصافية: <code>{value:+.2f}%</code> ({marker})")
        except (TypeError, ValueError):
            lines.append(f"النتيجة الصافية: <code>{_text(net_pnl)}</code>")
    elif lifecycle in ("PENDING_ORDER", "ENTRY_EXPIRED"):
        lines.append("النتيجة الصافية: <code>0.00%</code> — لم يدخل رأس المال حيز المخاطرة.")
    timeline = format_events_timeline(events if events is not None else _replay_events(replay))
    if lifecycle == "ENTRY_EXPIRED" and not timeline:
        lines += ["", "<b>📜 سجل مسار التوصية</b>", "▫️ انتهت صلاحية الأمر المعلق: لم يلامس السعر نقطة الدخول خلال 7 أيام من وقت النشر؛ لم تُفتح صفقة ولا أحداث ولا ربح أو خسارة."]
    elif lifecycle == "PENDING_ORDER" and not timeline:
        lines += ["", "<b>📜 سجل مسار التوصية</b>", "▫️ لم يلامس السعر نقطة الدخول خلال الأفق التاريخي المتحقق؛ لم تُفتح صفقة."]
    elif timeline:
        lines += ["", f"<b>📜 {REPLAY_EVENTS['heading']}</b>", REPLAY_EVENTS["explanation"], *timeline]
    if lifecycle in _LIFECYCLE_LABELS:
        lines.append(f"دورة الحياة: <code>{lifecycle}</code>")
    if replay.get("coverage_status"):
        lines.append(f"التغطية: <code>{_text(replay['coverage_status'])}</code>")
    return lines


__all__ = ["format_events_timeline", "format_financial_replay_result"]
