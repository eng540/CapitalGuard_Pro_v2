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


_GAP_CHECKS = (
    ("2", "NOT_SIGNAL_SUSPECT", "«ليست توصية» وفيها كلمات خطة وأرقام"),
    ("4", "NO_EVIDENCE/asset", "أصل بلا ذكر في النص (حد أدنى)"),
    ("5", "UNPRICED_ENTRY", "دخول بلا سعر"),
    ("8a", "LEVERAGE_UNUSUAL", "رافعة فوق 150x"),
    ("8b", "LEVERAGE_DROPPED", "رافعة بلا دليل في النص"),
    ("10", "DUPLICATE_ENTRY", "دخولان بالسعر نفسه"),
    ("11", "PCT_NOT_IN_EVIDENCE", "نسبة غير مرصودة في النص (حد أدنى)"),
    ("12a", "PCT_SUM", "نسب لا تجمع 100"),
    ("12b", "PARTIAL_TARGET_PCTS", "نسب لبعض الأهداف فقط"),
)


def verify_gap(session, days: int = 7, limit: int = 200) -> str:
    """Read-only gap measure for the owner admin chat: over the receipts of the last `days` days (newest first,
    capped at `limit`), count how many receipts each uncovered or partial verify check would have flagged, from the
    stored ai_routing record, contract and decision_reading plus the same text predicates verify uses. SELECT only:
    no writes, no message text, no user data in the output; counts and receipt IDs only. Checks 4 and 11 are lower
    bounds (the stored record keeps no evidence strings), and 'how many are actual errors' needs a human sample."""
    import re
    from datetime import datetime, timedelta, timezone
    from decimal import Decimal
    from capitalguard.infrastructure.db.models.historical_forwarding import HistoricalForwardReceipt
    from capitalguard.application.services import single_truth_extraction as ste
    from capitalguard.application.services.historical_ai_shadow import RECORD_KEY
    from capitalguard.application.services.historical_ai_routing import NON_SIGNAL
    from capitalguard.application.services.extraction_contract import EXTRACTED

    days = max(1, min(int(days), 30))
    limit = max(1, min(int(limit), 500))
    since = datetime.now(timezone.utc) - timedelta(days=days)
    rows = (
        session.query(HistoricalForwardReceipt.id, HistoricalForwardReceipt.raw_text, HistoricalForwardReceipt.metadata_json)
        .filter(HistoricalForwardReceipt.created_at >= since)
        .order_by(HistoricalForwardReceipt.id.desc())
        .limit(limit)
        .all()
    )

    def _dec(v):
        try:
            return Decimal(str(v))
        except Exception:
            return None

    hits: dict[str, list[int]] = {code: [] for code, _, _ in _GAP_CHECKS}
    no_record = 0
    for rid, raw_text, md in rows:
        rec = (md or {}).get(RECORD_KEY) or {}
        if not rec:
            no_record += 1
            continue
        text = raw_text or ""
        t = ste._norm(text)
        final = rec.get("final_reading") or {}
        fields = ((rec.get("contract") or {}).get("fields") or {})
        dr = (md or {}).get("decision_reading") or {}
        is_plan = final.get("entry") is not None or final.get("stop_loss") is not None or bool(final.get("targets"))
        # 2: NOT_SIGNAL_SUSPECT
        if rec.get("outcome") == NON_SIGNAL and ste._PLAN_WORDS.search(t) and ste._numbers_present(t):
            hits["2"].append(rid)
        # 4: asset quoted in text (lower bound: asset base absent from the text at all)
        asset = str(final.get("asset") or "")
        if asset and is_plan:
            base = re.sub(r"(usdt|usdc|busd|usd|perp)$", "", asset.lower()) or asset.lower()
            if base not in t:
                hits["4"].append(rid)
        # 5: UNPRICED_ENTRY (same text predicate verify uses)
        if is_plan and ste._unpriced_entry_in_text(text):
            hits["5"].append(rid)
        # 8: leverage unusual / dropped
        lev = dr.get("leverage")
        lev_field = fields.get("leverage") or {}
        if lev in (None, ""):
            lev = lev_field.get("value")
        if lev not in (None, ""):
            m = re.search(r"\d+", str(lev))
            if m and int(m.group(0)) > ste.MAX_STATED_LEVERAGE:
                hits["8a"].append(rid)
            if lev_field and lev_field.get("status") not in (None, EXTRACTED):
                hits["8b"].append(rid)
        # 10: DUPLICATE_ENTRY (two legs, same price)
        e1, e2 = _dec(final.get("entry")), _dec(final.get("entry_high"))
        if e1 is not None and e2 is not None and e1 == e2:
            hits["10"].append(rid)
        # 11: target pct not observed in the text (lower bound; the ambiguous case keeps no evidence to re-check)
        for tf in fields.get("targets") or []:
            cp = (tf or {}).get("close_percent") or {}
            if cp.get("value") not in (None, "") and cp.get("status") != EXTRACTED:
                hits["11"].append(rid)
                break
        # 12: PCT_SUM / PARTIAL_TARGET_PCTS on the stored final targets
        tvals = [tg.get("close_percent") for tg in (final.get("targets") or []) if isinstance(tg, dict)]
        pcts = [p for p in (_dec(v) for v in tvals) if p is not None]
        if tvals:
            if len(pcts) == len(tvals) and pcts and sum(pcts) != Decimal(100):
                hits["12a"].append(rid)
            elif 0 < len(pcts) < len(tvals):
                hits["12b"].append(rid)

    def _ids(code: str) -> str:
        ids = hits[code]
        shown = ", ".join(str(i) for i in ids[:12])
        return shown + (f" +{len(ids) - 12}" if len(ids) > 12 else "") if ids else "-"

    out = [f"فجوة verify (قراءة فقط): آخر {days} يومًا، حد {limit} إيصالًا", f"فُحص {len(rows)} | بلا سجل ai_routing: {no_record}"]
    for code, name, label in _GAP_CHECKS:
        out.append(f"{code} {name} ({label}): {len(hits[code])} | إيصالات: {_ids(code)}")
    out.append("«كم منها خطأ فعلًا» يحتاج مراجعة بشرية لعينة ولا يُحسب آليًا. الفحصان 4 و11 حدان أدنى (لا تُحفظ عبارات الدليل).")
    return "\n".join(out)
