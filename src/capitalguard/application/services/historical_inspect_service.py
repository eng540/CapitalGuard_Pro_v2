"""Read-only inspection of one forwarded receipt for the owner admin chat. No writes, no secrets, no raw provider text."""
from __future__ import annotations

import json
import os
from typing import Any

_REC_SCALARS = ("mode", "outcome", "failure_class", "assumptions", "unresolved_reasons", "conflicts", "unread_numbers")


def _env_flag(name: str) -> str:
    v = (os.getenv(name) or "").strip().replace("\n", " ").replace("\r", " ")[:80]
    return v or "(غير مضبوط)"


def _short(v: Any, n: int = 700) -> str:
    try:
        t = json.dumps(v, ensure_ascii=False, default=str)
    except Exception:
        t = str(v)
    return t if len(t) <= n else t[:n] + "…"


def inspect_receipt(session, source_message_id: int, limit: int = 2) -> str:
    from capitalguard.application.services.historical_ai_shadow import RECORD_KEY
    from capitalguard.infrastructure.db.models import HistoricalForwardReceipt
    from capitalguard.infrastructure.db.models.historical_signal import HistoricalSignal, HistoricalSignalEvent

    rows = (
        session.query(HistoricalForwardReceipt)
        .filter(HistoricalForwardReceipt.source_message_id == int(source_message_id))
        .order_by(HistoricalForwardReceipt.id.desc())
        .limit(limit)
        .all()
    )
    if not rows:
        return "لا إيصال لهذا المعرّف."
    out: list[str] = []
    for r in rows:
        md = r.metadata_json or {}
        rec = md.get(RECORD_KEY) or {}
        out.append(f"إيصال {r.id} | مصدر {r.source_chat_id}/{r.source_message_id} | نشر {r.source_message_timestamp} | حالة {r.validation_status}")
        out.append("سجل AI_FIRST: " + (_short({k: rec.get(k) for k in _REC_SCALARS if rec.get(k) not in (None, [], {})}) if rec else "لا يوجد"))
        data = rec.get("data") or rec.get("candidate") or {}
        if isinstance(data, dict):
            keep = {k: data.get(k) for k in ("asset", "side", "market", "entry", "entry_high", "entry_kind", "entry_type", "stop_loss", "targets", "status", "event_kind") if k in data}
            out.append("قيم النموذج: " + _short(keep))
        out.append("حقول العقد: " + _short({n: (f.get("status") if isinstance(f, dict) else "list") for n, f in ((rec.get("contract") or {}).get("fields") or {}).items()}, 400))
        out.append("بوابة: " + _short(rec.get("gate") or {}, 400))
        out.append("قراءة القرار: " + _short(md.get("decision_reading"), 500) + " | event_kind=" + _short(md.get("event_kind"), 60))
        out.append("مفاتيح metadata: " + ", ".join(sorted(str(k) for k in md.keys()))[:300])
        # Retry bookkeeping (counts, classes, ISO times only; no secrets, no provider text): initial failed-read class
        # (ai_read_failure), attempt count and last attempt time (ai_retry.n / last_at), final mark (notified).
        out.append("فشل القراءة الأولى: " + _short(md.get("ai_read_failure") or {}, 300))
        out.append("إعادة المحاولة: " + _short(md.get("ai_retry") or {}, 300))
        sigs = []
        if r.evidence_id:
            sigs = session.query(HistoricalSignal).filter(HistoricalSignal.evidence_id == r.evidence_id).limit(2).all()
        for s in sigs:
            out.append(f"إشارة {s.public_ref}: {s.asset} {s.side} سوق={s.market} دخول={s.entry} وقف={s.stop_loss} أهداف={_short(s.targets, 200)}")
            from capitalguard.infrastructure.db.models.historical_replay_run import HistoricalReplayRun
            for run in session.query(HistoricalReplayRun).filter(HistoricalReplayRun.signal_id == s.id).order_by(HistoricalReplayRun.id.desc()).limit(2).all():
                out.append(
                    f"  تشغيل {run.id} حالة={run.status} نافذة={run.window_start}→{run.window_end} فعلي={run.actual_start}→{run.actual_end} "
                    f"تغطية={run.coverage_status}/{run.coverage_ratio} فاصل={run.interval} مصدر={run.data_source} جودة={run.quality_status} "
                    f"غموض={run.ambiguity_status} فشل={run.failure_reason} وصف={_short(run.provider_metadata, 300)}"
                )
            evs = (
                session.query(HistoricalSignalEvent)
                .filter(HistoricalSignalEvent.signal_id == s.id)
                .order_by(HistoricalSignalEvent.event_timestamp)
                .limit(6)
                .all()
            )
            for e in evs:
                out.append(f"  حدث {e.event_type} @ {e.event_timestamp} سعر={e.price} حالة={e.replay_status} بيانات={_short(e.event_data, 260)}")
        out.append("—")
    return "\n".join(out)[:3900]


def ops_counters(session) -> str:
    """Read-only counters for the owner admin chat: retry queue, publication deliveries, and a silent-zero proxy
    (closed user trades that have a close price but a null or zero stored pnl). SELECT only, no raw content."""
    from sqlalchemy import func
    from capitalguard.infrastructure.db.models import UserTrade, UserTradeStatusEnum
    from capitalguard.infrastructure.db.models.ai_retry_job import AiRetryJob
    from capitalguard.infrastructure.db.models.publication_delivery import PublicationDelivery

    def _by_status(model, ts_col):
        rows = session.query(model.status, func.count(model.id), func.max(ts_col)).group_by(model.status).all()
        return [f"{s}={n} آخر={t.isoformat() if t else '-'}" for s, n, t in rows] or ["لا صفوف"]

    open_jobs = (
        session.query(AiRetryJob.status, AiRetryJob.last_error_code, func.count(AiRetryJob.id), func.min(AiRetryJob.attempts),
                      func.max(AiRetryJob.attempts), func.min(AiRetryJob.next_attempt_at), func.min(AiRetryJob.created_at))
        .filter(AiRetryJob.status.in_(("QUEUED", "RUNNING", "EXHAUSTED")))
        .group_by(AiRetryJob.status, AiRetryJob.last_error_code).all()
    )
    open_lines = [
        f"  {st} خطأ={err or '-'} عدد={n} محاولات={lo}..{hi} أقدم موعد={nx.isoformat() if nx else '-'} أقدم إنشاء={cr.isoformat() if cr else '-'}"
        for st, err, n, lo, hi, nx, cr in open_jobs
    ]
    zero = (
        session.query(func.count(UserTrade.id))
        .filter(UserTrade.status == UserTradeStatusEnum.CLOSED, UserTrade.close_price.isnot(None))
        .filter((UserTrade.pnl_percentage.is_(None)) | (UserTrade.pnl_percentage == 0))
        .scalar()
    )
    closed = session.query(func.count(UserTrade.id)).filter(UserTrade.status == UserTradeStatusEnum.CLOSED).scalar()
    modes = (
        "الأوضاع (قيمة عملية البوت فقط، ليست دليلًا على ai-service؛ قيمتان غير سرّيتين): "
        f"HISTORICAL_AI_ROUTING_MODE={_env_flag('HISTORICAL_AI_ROUTING_MODE')}"
        f" ، SINGLE_TRUTH_READER_ENABLED={_env_flag('SINGLE_TRUTH_READER_ENABLED')}"
    )
    return "\n".join(
        [modes, "ai_retry_jobs: " + " | ".join(_by_status(AiRetryJob, AiRetryJob.updated_at)),
         "publication_deliveries: " + " | ".join(_by_status(PublicationDelivery, PublicationDelivery.updated_at)),
         "ai_retry مفتوحة:" + ("\n" + "\n".join(open_lines) if open_lines else " لا شيء"),
         f"صفقات مغلقة: {closed or 0} ، منها بسعر إغلاق وPnL فارغ/صفر: {zero or 0}"]
    )
