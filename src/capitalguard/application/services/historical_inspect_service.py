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


# Arabic naming for every stored failure value the owner can be shown here
# (AI failure class, retry last class, replay failure reason, retry-queue
# last error). The stored value is internal vocabulary -- an ``AI_*`` /
# ``SANITY_*`` code, a static provider message, ``AGG_TRADES_UNAVAILABLE:
# <Exception>``, or a bare exception class name -- so it is named in Arabic
# and never printed raw. An unknown value gets an honest generic Arabic
# line; the stored record itself keeps the detail for the logs/records.
_FAILURE_AR = {
    "AiProviderError": "خدمة قراءة الذكاء الاصطناعي غير متاحة",
    "AI_PROVIDER_UNAVAILABLE": "خدمة قراءة الذكاء الاصطناعي غير متاحة",
    "provider_unavailable": "خدمة قراءة الذكاء الاصطناعي غير متاحة",
    "AI_AI_UNREACHABLE": "تعذّر الوصول إلى خدمة قراءة الذكاء الاصطناعي",
    "AI_LLM_UNEXPECTED": "رد غير متوقع من خدمة قراءة الذكاء الاصطناعي",
    "AI_PROVIDER_RATE_LIMITED": "خدمة قراءة الذكاء الاصطناعي مشغولة مؤقتًا (حد الاستخدام)",
    "provider_rate_limited": "خدمة قراءة الذكاء الاصطناعي مشغولة مؤقتًا (حد الاستخدام)",
    "AI_DEADLINE": "انتهت مهلة قراءة الذكاء الاصطناعي",
    "BAD_REPLY": "رد غير قابل للفهم من خدمة قراءة الذكاء الاصطناعي",
    "AI_NOT_CONFIGURED": "قارئ الذكاء الاصطناعي غير مهيأ",
    "SINGLE_TRUTH_NOT_CONFIGURED": "قارئ الذكاء الاصطناعي غير مهيأ",
    "SINGLE_TRUTH_READER_DISABLED": "قارئ الذكاء الاصطناعي موقوف",
    "SINGLE_TRUTH_PENDING": "قراءة الذكاء الاصطناعي لم تكتمل بعد",
    "SINGLE_TRUTH_UNREADABLE": "قراءة الذكاء الاصطناعي غير قابلة للفهم بعد إعادة الطلب",
    "PROVIDER_FAILURE": "تعذّر مزوّد قراءة الذكاء الاصطناعي",
    "AI_MALFORMED_OUTPUT": "قراءة ذكاء اصطناعي بصيغة غير صالحة",
    "AI_EMPTY_READ": "قراءة ذكاء اصطناعي فارغة",
    "AI_MULTIPLE_SIGNALS": "أكثر من خطة تداول في رسالة واحدة",
    "AI_UNVERIFIED_FIELDS": "حقول قراءة لم تُتحقق في نص الرسالة",
    # AI_UNVERIFIED is the expected gated outcome when some price fields
    # could not be matched to the source text: the flagged values stay
    # in the record for review (historical_ai_shadow.gate_ai_decision).
    "AI_UNVERIFIED": "قراءة ذكاء اصطناعي لم يكتمل التحقق من بعض حقولها في نص الرسالة، وقيمها المعلّمة محفوظة للمراجعة",
    # VERDICT_SENT is not an error: the shortened verdict already went
    # out and the job keeps retrying in the queue (historical_ai_retry).
    "VERDICT_SENT": "أُرسل الرد المختصر والعمل في الطابور",
    "SANITY_ENTRY_IMPLAUSIBLE": "سعر دخول يبعد 10 أضعاف أو أكثر عن سعر السوق وقت النشر",
    "SANITY_TARGET_WRONG_SIDE": "هدف في الجهة الخاطئة من سعر الدخول",
    "INVALID_OHLCV_VALUES": "بيانات شموع تاريخية غير صالحة",
    "CANDLE_AFTER_REPLAY_END": "شمعة تاريخية بعد نهاية فترة المحاكاة",
    "PROVIDER_UNAVAILABLE": "تعذّر جلب بيانات السوق التاريخية من المصدر",
    "HistoricalMarketProviderError": "تعذّر جلب بيانات السوق التاريخية من المصدر",
    "HistoricalProviderThrottled": "مصدر بيانات السوق التاريخية حجب الطلبات مؤقتًا",
    "HistoricalSignalValidationError": "بيانات الرسالة أو فترة المحاكاة لم تجتز فحص الصلاحية",
}


def failure_ar(value: Any) -> str:
    """Arabic name for a stored failure class/reason/code (display only)."""
    text = str(value or "").strip()
    if not text:
        return "-"
    code = text.split(":", 1)[0].strip()
    if code in _FAILURE_AR:
        return _FAILURE_AR[code]
    if code == "AGG_TRADES_UNAVAILABLE":
        return "تعذّر جلب الصفقات المجمعة لحسم ترتيب الأحداث داخل الشمعة"
    low = text.lower()
    if "no evidence" in low:
        return "لا شموع مكتملة من المنصة للفترة المطلوبة"
    if text.startswith(("Historical candle", "Aggregate trade")) or "throttled by provider" in low or "provider throttle" in low:
        return "تعذّر جلب بيانات السوق التاريخية من المصدر"
    return "تعذّر داخلي دون وصف عربي معروف (التفصيل محفوظ في السجل)"


# The routing record stores ``failure_class or outcome`` in
# ``unresolved_reasons`` (historical_ai_routing_record), so an outcome value
# can reach this face through either field. Known outcomes are named in
# Arabic; anything else goes through ``failure_ar`` (known failure name or
# the honest generic line) -- never the raw stored value.
_OUTCOME_AR = {
    "AI_PARSED": "قراءة ذكاء اصطناعي مكتملة",
    "AI_UNVERIFIED": "قراءة ذكاء اصطناعي لم يكتمل التحقق من بعض حقولها في نص الرسالة، وقيمها المعلّمة محفوظة للمراجعة",
    "NON_SIGNAL": "ليست توصية تداول",
}


def _reason_ar(value: Any) -> Any:
    """Arabic display for one stored unresolved reason / outcome value.

    Legitimate operational values (a count, a timing) are shown as stored;
    every string is internal vocabulary and is named in Arabic, known or
    unknown -- a raw class name or code never reaches the owner face.
    """
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value
    text = str(value or "").strip()
    if text in _OUTCOME_AR:
        return _OUTCOME_AR[text]
    return failure_ar(value)


_FAILURE_KEYS = frozenset({"failure_class", "last_class", "failure_reason", "last_error_code", "error_code", "class"})


def _failure_values_ar(value: Any) -> Any:
    """Copy of a stored dict/list with failure-bearing values named in Arabic.

    Only failure keys (and a raw ``AGG_TRADES_UNAVAILABLE:<Exception>`` /
    ``reason`` string of that shape) are rewritten; every other operational
    value the owner asked to inspect is shown as stored.
    """
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if k in _FAILURE_KEYS and isinstance(v, (str, type(None))):
                out[k] = failure_ar(v) if v else v
            elif k == "reason" and isinstance(v, str) and v.split(":", 1)[0].strip() == "AGG_TRADES_UNAVAILABLE":
                out[k] = failure_ar(v)
            else:
                out[k] = _failure_values_ar(v)
        return out
    if isinstance(value, list):
        return [_failure_values_ar(v) for v in value]
    return value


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
        _rec_view = {k: rec.get(k) for k in _REC_SCALARS if rec.get(k) not in (None, [], {})}
        if _rec_view.get("failure_class"):
            _rec_view["failure_class"] = failure_ar(_rec_view["failure_class"])
        if _rec_view.get("outcome"):
            _rec_view["outcome"] = _reason_ar(_rec_view["outcome"])
        if isinstance(_rec_view.get("unresolved_reasons"), list):
            _rec_view["unresolved_reasons"] = [_reason_ar(x) for x in _rec_view["unresolved_reasons"]]
        out.append("سجل AI_FIRST: " + (_short(_rec_view) if rec else "لا يوجد"))
        data = rec.get("data") or rec.get("candidate") or {}
        if isinstance(data, dict):
            keep = {k: data.get(k) for k in ("asset", "side", "market", "entry", "entry_high", "entry_levels", "entry_kind", "entry_type", "stop_loss", "targets", "status", "event_kind") if k in data}
            out.append("قيم النموذج: " + _short(keep))
        out.append("حقول العقد: " + _short({n: (f.get("status") if isinstance(f, dict) else "list") for n, f in ((rec.get("contract") or {}).get("fields") or {}).items()}, 400))
        out.append("بوابة: " + _short(rec.get("gate") or {}, 400))
        out.append("قراءة القرار: " + _short(md.get("decision_reading"), 500) + " | event_kind=" + _short(md.get("event_kind"), 60))
        out.append("مفاتيح metadata: " + ", ".join(sorted(str(k) for k in md.keys()))[:300])
        # Retry bookkeeping (counts, classes, ISO times only; no secrets, no provider text): initial failed-read class
        # (ai_read_failure), attempt count and last attempt time (ai_retry.n / last_at), final mark (notified).
        out.append("فشل القراءة الأولى: " + _short(_failure_values_ar(md.get("ai_read_failure") or {}), 300))
        out.append("إعادة المحاولة: " + _short(_failure_values_ar(md.get("ai_retry") or {}), 300))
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
                    f"غموض={run.ambiguity_status} فشل={failure_ar(run.failure_reason) if run.failure_reason else '-'} وصف={_short(run.provider_metadata, 300)}"
                )
            evs = (
                session.query(HistoricalSignalEvent)
                .filter(HistoricalSignalEvent.signal_id == s.id)
                .order_by(HistoricalSignalEvent.event_timestamp)
                .limit(6)
                .all()
            )
            for e in evs:
                out.append(f"  حدث {e.event_type} @ {e.event_timestamp} سعر={e.price} حالة={e.replay_status} بيانات={_short(_failure_values_ar(e.event_data), 260)}")
        out.append("—")
    return "\n".join(out)[:3900]


def inspect_receipt_state(session, receipt_id: int) -> str:
    """Read-only ops state for ONE receipt by its own id: numbers, keys and an 8-char hash prefix only, never text.
    Companion to inspect_receipt (which keys on the source message id); built to trace how a receipt moved."""
    from capitalguard.infrastructure.db.models import HistoricalForwardReceipt, HistoricalImportBatch

    r = session.query(HistoricalForwardReceipt).filter(HistoricalForwardReceipt.id == int(receipt_id)).one_or_none()
    if r is None:
        return "لا إيصال لهذا المعرّف."
    md = r.metadata_json or {}
    batch = session.query(HistoricalImportBatch).filter(HistoricalImportBatch.id == r.batch_id).one_or_none() if r.batch_id else None
    review = ((batch.metadata_json or {}).get("owner_review") or {}) if batch else {}
    approved = review.get("approved")
    hash8 = str(r.content_hash or "")[:8]
    return "\n".join([
        f"إيصال {r.id} | حالة {r.validation_status or '-'} | سبب {r.rejection_reason or '-'} | أُنشئ {r.created_at}",
        f"دفعة {r.batch_id or '-'} | حالة الدفعة {(batch.status if batch else '-')} | اعتماد المالك {('نعم' if approved is True else 'لا' if approved is False else '-')}",
        f"intake_mode: {md.get('intake_mode') or '-'} | evidence_id: {r.evidence_id or '-'}",
        f"مصدر {r.source_chat_id or '-'}/{r.source_message_id or '-'} | هاش: {hash8 or '-'}",
    ])


def active_user_counts(session, days: int = 30) -> str:
    """Read-only counts for the owner admin chat, for the flag-flip decision (owner-approved single count): how many distinct
    users were ACTIVE in the last `days` days (forwarded something that was parsed, or created a user trade), the total user
    rows, and how many distinct users a first alert on an old NULL-market recommendation would reach (the recommendation's
    analyst plus every user trade tracking it, open recommendations only). SELECT only. Numbers only: no ids, no names, no text."""
    from datetime import datetime, timedelta, timezone
    from sqlalchemy import func
    from capitalguard.infrastructure.db.models import Recommendation, RecommendationStatusEnum, User, UserTrade
    from capitalguard.infrastructure.db.models.parsing import ParsingAttempt

    days = max(1, min(int(days), 365))
    since = datetime.now(timezone.utc) - timedelta(days=days)
    parsed = {r[0] for r in session.query(ParsingAttempt.user_id).filter(ParsingAttempt.created_at >= since).distinct().all()}
    traded = {r[0] for r in session.query(UserTrade.user_id).filter(UserTrade.created_at >= since).distinct().all()}
    open_null = session.query(Recommendation.id, Recommendation.analyst_id).filter(
        Recommendation.market.is_(None),
        Recommendation.status.in_((RecommendationStatusEnum.PENDING, RecommendationStatusEnum.ACTIVE))).all()
    affected = {a for _i, a in open_null}
    if open_null:
        affected |= {r[0] for r in session.query(UserTrade.user_id).filter(
            UserTrade.source_recommendation_id.in_([i for i, _a in open_null])).distinct().all()}
    total = session.query(func.count(User.id)).scalar() or 0
    return "\n".join([
        f"نافذة: {days} يومًا",
        f"مستخدمون نشطون (تحليل أو صفقة): {len(parsed | traded)}",
        f"  منهم أرسلوا ما حُلِّل: {len(parsed)}",
        f"  منهم أنشأوا صفقة: {len(traded)}",
        f"إجمالي صفوف المستخدمين: {total}",
        f"توصيات مفتوحة بسوق NULL: {len(open_null)}، مستخدمون سيصلهم أول تنبيه: {len(affected)}",
    ])


WATCH_ITEMS_MAX = 12   # about 175 characters a row: 12 rows stay far under Telegram's 4096-character message limit


def watch_items(session, limit: int = 10) -> str:
    """Read-only list of the most recent WATCH items for the owner admin chat: id, asset, side, status, timestamps, the replay
    marker, and the type and time of the item's newest event. SELECT only. No user ids, no names, no message text."""
    from sqlalchemy import func
    from capitalguard.infrastructure.db.models import UserTrade
    from capitalguard.infrastructure.db.models.user_trade_event import UserTradeEvent

    limit = max(1, min(int(limit), WATCH_ITEMS_MAX))
    rows = session.query(UserTrade).filter(UserTrade.tracking_kind == "WATCH").order_by(UserTrade.id.desc()).limit(limit).all()
    total = session.query(func.count(UserTrade.id)).filter(UserTrade.tracking_kind == "WATCH").scalar() or 0
    open_n = session.query(func.count(UserTrade.id)).filter(UserTrade.tracking_kind == "WATCH", UserTrade.closed_at.is_(None)).scalar() or 0

    def _t(v):
        return v.isoformat() if v else "-"
    out = [f"عناصر المراقبة: {total}، مفتوحة: {open_n}، المعروض: {len(rows)}"]
    # Counts only (no ids): by status, and how many carry a replay marker. Lets the owner size a change to WATCH tracking.
    by_status = {}
    for st, n in session.query(UserTrade.status, func.count(UserTrade.id)).filter(UserTrade.tracking_kind == "WATCH").group_by(UserTrade.status).all():
        by_status[str(getattr(st, "value", st))] = n
    marked = session.query(func.count(UserTrade.id)).filter(UserTrade.tracking_kind == "WATCH", UserTrade.replay_marker_at.isnot(None)).scalar() or 0
    out.append("حسب الحالة: " + ("، ".join(f"{k}={v}" for k, v in sorted(by_status.items())) or "-") + f"، بعلامة إعادة: {marked}")
    for r in rows:
        ev = session.query(UserTradeEvent.event_type, UserTradeEvent.event_timestamp).filter(
            UserTradeEvent.user_trade_id == r.id).order_by(UserTradeEvent.id.desc()).first()
        status = getattr(r.status, "value", r.status)
        out.append(f"#{r.id} {r.asset} {r.side} حالة={status} أُنشئ={_t(r.created_at)} نُشر={_t(r.original_published_at)} "
                   f"علامة_الإعادة={_t(r.replay_marker_at)} أُغلق={_t(r.closed_at)} "
                   f"آخر_حدث={ev[0] if ev else '-'}@{_t(ev[1]) if ev else '-'}")
    return "\n".join(out)


def protection_counts(session) -> str:
    """Read-only COUNTS of ACTIVE recommendations that the strategy engine evaluates, for the owner admin chat. By profit-stop mode,
    plus how many have a break-even rule and how many already have the stop at or beyond entry. SELECT only. Counts only: no ids, no users."""
    from sqlalchemy import func
    from capitalguard.infrastructure.db.models import Recommendation, RecommendationStatusEnum

    base = session.query(Recommendation).filter(Recommendation.status == RecommendationStatusEnum.ACTIVE)
    active = base.count()
    prot = base.filter(Recommendation.profit_stop_active.is_(True))
    by_mode = dict(prot.with_entities(Recommendation.profit_stop_mode, func.count(Recommendation.id)).group_by(Recommendation.profit_stop_mode).all())
    be = prot.filter(Recommendation.break_even_after_profit_pct.isnot(None)).count()
    long_beyond = prot.filter(Recommendation.side == "LONG", Recommendation.stop_loss >= Recommendation.entry).count()
    short_beyond = prot.filter(Recommendation.side == "SHORT", Recommendation.stop_loss <= Recommendation.entry).count()
    modes = "، ".join(f"{k}={v}" for k, v in sorted(by_mode.items())) or "-"
    return (f"صفقات ACTIVE: {active}، بحماية فعّالة: {sum(by_mode.values())}\n"
            f"حسب الوضع: {modes}\n"
            f"بقاعدة break-even: {be}\n"
            f"وقفها عند/فوق الدخول أصلًا: LONG={long_beyond}، SHORT={short_beyond}")


DB_DEFAULTS_EXPECTED = {
    ("ai_retry_jobs", "kind"): "FORWARD",
    ("channel_catalog", "is_active"): "true",
    ("dedup_ledger", "outcome"): "accepted",
    ("scoped_identity_counters", "next_value"): "1",
    ("scoped_identity_counters", "scope_id"): "0",
    ("user_trades", "status"): "WATCHLIST",
    ("watched_channels", "is_active"): "true",
}


def _norm_default(raw):
    """'FORWARD'::character varying -> FORWARD ; true -> true ; None -> None."""
    if raw is None:
        return None
    return str(raw).split("::")[0].strip().strip("'")


def compare_db_defaults(found: dict) -> str:
    """Pure: found maps (table, column) -> raw column_default (or missing). One line per expected column plus a summary."""
    out, bad = [], 0
    for key, want in DB_DEFAULTS_EXPECTED.items():
        got = _norm_default(found.get(key))
        ok = got is not None and got.lower() == want.lower()
        bad += 0 if ok else 1
        out.append(f"{'OK' if ok else 'DIFF'} {key[0]}.{key[1]} المتوقع={want} الحالي={got if got is not None else 'غير موجود'}")
    return f"افتراضيات القاعدة الحية: {len(DB_DEFAULTS_EXPECTED) - bad}/{len(DB_DEFAULTS_EXPECTED)} مطابقة\n" + "\n".join(out)


def db_defaults(session) -> str:
    """Read-only: SELECT column_default from information_schema for the 7 columns the model-vs-migration baseline lists."""
    from sqlalchemy import text
    rows = session.execute(text(
        "SELECT table_name, column_name, column_default FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name IN "
        "('ai_retry_jobs','channel_catalog','dedup_ledger','scoped_identity_counters','user_trades','watched_channels')")).all()
    found = {(r[0], r[1]): r[2] for r in rows}
    return compare_db_defaults(found)


def ops_counters(session) -> str:
    """Read-only counters for the owner admin chat: retry queue, publication deliveries, a silent-zero proxy
    (closed user trades that have a close price but a null or zero stored pnl), and the deferred-read states.
    SELECT only, no raw content."""
    from sqlalchemy import cast, func, String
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
    # VERDICT_SENT is a state, not an error: the shortened verdict
    # already went out and the job is still queued for retry.
    open_lines = [
        f"  {st} {'حالة' if err == 'VERDICT_SENT' else 'خطأ'}={failure_ar(err)} عدد={n} محاولات={lo}..{hi} أقدم موعد={nx.isoformat() if nx else '-'} أقدم إنشاء={cr.isoformat() if cr else '-'}"
        for st, err, n, lo, hi, nx, cr in open_jobs
    ]
    zero = (
        session.query(func.count(UserTrade.id))
        .filter(UserTrade.status == UserTradeStatusEnum.CLOSED, UserTrade.close_price.isnot(None))
        .filter((UserTrade.pnl_percentage.is_(None)) | (UserTrade.pnl_percentage == 0))
        .scalar()
    )
    from capitalguard.infrastructure.db.models.historical_forwarding import HistoricalForwardReceipt

    def _state_line(status):
        n, oldest = session.query(func.count(HistoricalForwardReceipt.id), func.min(HistoricalForwardReceipt.created_at)).filter(
            HistoricalForwardReceipt.validation_status == status).first()
        return f"{status}: {n or 0} أقدم={oldest.isoformat() if oldest else '-'}"

    from capitalguard.application.services.publication_outbox_service import LIVE_ANCHOR_BLOCKED, LIVE_SEND_UNCONFIRMED
    live_errors = (LIVE_ANCHOR_BLOCKED, LIVE_SEND_UNCONFIRMED)
    live_failures = dict(session.query(PublicationDelivery.last_error, func.count(PublicationDelivery.id)).filter(
        PublicationDelivery.status == 'FAILED', PublicationDelivery.last_error.in_(live_errors),
    ).group_by(PublicationDelivery.last_error).all())
    live_line = "live_lifecycle_notices: " + " | ".join(f"{code}={live_failures.get(code, 0)}" for code in live_errors)

    auto_after_defer = session.query(func.count(HistoricalForwardReceipt.id)).filter(
        HistoricalForwardReceipt.validation_status == "INGESTED",
        cast(HistoricalForwardReceipt.metadata_json, String).like('%"auto_ingested_after_defer": true%'),
    ).scalar()
    from capitalguard.interfaces.telegram.historical_receipt_retry import (
        AWAITING_CONTENT_MAX_ATTEMPTS, AWAITING_MAX_ATTEMPTS, AWAITING_PROVIDER_MAX_AGE_SECONDS, AWAITING_STEADY_SPACING_SECONDS,
    )
    deferred_caps = (
        f"حدود إعادة قراءة المؤجلة: مزوّد حتى {AWAITING_PROVIDER_MAX_AGE_SECONDS // 3600}س بتباعد متزايد حتى {AWAITING_STEADY_SPACING_SECONDS // 3600}س"
        f" (سقف {AWAITING_MAX_ATTEMPTS} محاولة)؛ محتوى {AWAITING_CONTENT_MAX_ATTEMPTS} محاولتان"
    )
    closed = session.query(func.count(UserTrade.id)).filter(UserTrade.status == UserTradeStatusEnum.CLOSED).scalar()
    modes = (
        "الأوضاع (قيمة عملية البوت فقط، ليست دليلًا على ai-service؛ قيمتان غير سرّيتين): "
        f"HISTORICAL_AI_ROUTING_MODE={_env_flag('HISTORICAL_AI_ROUTING_MODE')}"
        f" ، SINGLE_TRUTH_READER_ENABLED={_env_flag('SINGLE_TRUTH_READER_ENABLED')}"
        f" ، HISTORICAL_AI_RECEIPT_RETRY_ENABLED={_env_flag('HISTORICAL_AI_RECEIPT_RETRY_ENABLED')}"
    )
    return "\n".join(
        [modes, "ai_retry_jobs: " + " | ".join(_by_status(AiRetryJob, AiRetryJob.updated_at)),
         "publication_deliveries: " + " | ".join(_by_status(PublicationDelivery, PublicationDelivery.updated_at)),
         live_line,
         "ai_retry مفتوحة:" + ("\n" + "\n".join(open_lines) if open_lines else " لا شيء"),
         f"صفقات مغلقة: {closed or 0} ، منها بسعر إغلاق وPnL فارغ/صفر: {zero or 0}",
         "إيصالات مؤجلة/مستنفدة: " + _state_line("AWAITING_AI_READ") + " | " + _state_line("AI_READ_EXHAUSTED")
         + " | " + _state_line("REVIEW_REQUIRED") + f" | AUTO_INGESTED_AFTER_DEFER: {auto_after_defer or 0}",
         deferred_caps]
    )


_GAP_CHECKS = (
    ("2", "NOT_SIGNAL_SUSPECT", "«ليست توصية» وفيها كلمات خطة وأرقام"),
    ("4", "NO_EVIDENCE/asset", "أصل بلا ذكر في النص (حد أدنى)"),
    ("5", "UNPRICED_ENTRY", "دخول بلا سعر"),
    ("8a", "LEVERAGE_UNUSUAL", "رافعة فوق 150x"),
    ("8b", "LEVERAGE_DROPPED", "رافعة بلا دليل في النص"),
    ("10", "DUPLICATE_ENTRY", "دخولان بالسعر نفسه"),
    ("11", "PCT_NOT_IN_EVIDENCE", "نسبة غير مرصودة في النص (حد أدنى)"),
    ("11z", "PCT_UNSET", "نسبة صفر بديلة (الحصص لم تُحدد أصلًا؛ معلوماتي ويُحسب منفصلًا)"),
    ("12a", "PCT_SUM", "نسب لا تجمع 100"),
    ("12b", "PARTIAL_TARGET_PCTS", "نسب لبعض الأهداف فقط"),
    ("12c", "PCT_UNSPECIFIED_WITH_NUMBERS", "نسب غير محددة (صفر) وأرقام حصص قرب الأهداف"),
    ("13a", "ENTRY_EQ_STOP", "الدخول يساوي الوقف"),
    ("13b", "STOP_WRONG_SIDE", "الوقف في جهة مخالفة للاتجاه"),
    ("13c", "TARGET_WRONG_SIDE", "هدف في جهة مخالفة للاتجاه"),
    ("14", "PRICE_SCALE_SUSPECT", "فاصل آلاف قُرئ فاصلة عشرية (مقياس ×1000)"),
    ("15", "PRICE_SCALE_PLAIN", "سعر مخزن = ×1000 أو ÷1000 من رقم صريح بلا فاصل في النص (معلوماتي)"),
)


def _price_levels(final, _dec):
    """All stored price levels of the final reading as Decimals, plus the target prices in order."""
    prices = set()
    t_prices = []
    for pv in (final.get("entry"), final.get("entry_high"), final.get("stop_loss"), final.get("stop_close")):
        dp = _dec(pv)
        if dp is not None:
            prices.add(dp)
    for tg in (final.get("targets") or []):
        if isinstance(tg, dict):
            dp = _dec(tg.get("price"))
            if dp is not None:
                t_prices.append(dp)
                prices.add(dp)
    return prices, t_prices


def _text_numbers(t, ste):
    """Bare number tokens of the normalized text as (value, token index); k/m multipliers applied."""
    out = []
    for i, m in enumerate(ste._NUM.finditer(t)):
        d = ste._to_decimal(m.group(1))
        if d is None:
            continue
        out.append((d * {"k": 1000, "m": 1000000}.get(m.group(2), 1), i))
    return out


def _near_value(tokens, value, anchor):
    """True when a token equal to `value` sits within two tokens of a token equal to `anchor`."""
    vi = [i for d, i in tokens if d == value]
    ai = [i for d, i in tokens if d == anchor]
    return any(abs(a - b) <= 2 for a in vi for b in ai)


def _receipt_flags(raw_text, md, *, _dec, re, ste, RECORD_KEY, NON_SIGNAL, EXTRACTED):
    """verify-gap flags for one receipt row from its stored record + raw text. None when no ai_routing record."""
    rec = (md or {}).get(RECORD_KEY) or {}
    if not rec:
        return None
    from decimal import Decimal
    text = raw_text or ""
    t = ste._norm(text)
    final = rec.get("final_reading") or {}
    fields = ((rec.get("contract") or {}).get("fields") or {})
    dr = (md or {}).get("decision_reading") or {}
    is_plan = final.get("entry") is not None or final.get("stop_loss") is not None or bool(final.get("targets"))
    out = set()
    if rec.get("outcome") == NON_SIGNAL and ste._PLAN_WORDS.search(t) and ste._numbers_present(t):
        out.add("2")
    asset = str(final.get("asset") or "")
    if asset and is_plan:
        base = re.sub(r"(usdt|usdc|busd|usd|perp)$", "", asset.lower()) or asset.lower()
        if base not in t:
            out.add("4")
    if is_plan and ste._unpriced_entry_in_text(text):
        out.add("5")
    lev = dr.get("leverage")
    lev_field = fields.get("leverage") or {}
    if lev in (None, ""):
        lev = lev_field.get("value")
    if lev not in (None, ""):
        m = re.search(r"\d+", str(lev))
        if m and int(m.group(0)) > ste.MAX_STATED_LEVERAGE:
            out.add("8a")
        if lev_field and lev_field.get("status") not in (None, EXTRACTED):
            out.add("8b")
    e1, e2 = _dec(final.get("entry")), _dec(final.get("entry_high"))
    if e1 is not None and e2 is not None and e1 == e2:
        out.add("10")
    prices, t_prices = _price_levels(final, _dec)
    tokens = _text_numbers(t, ste)

    def _share_like(d):
        return d is not None and Decimal(0) < d <= Decimal(100) and d not in prices and any(
            _near_value(tokens, d, tp) for tp in t_prices)

    ft = [tg for tg in (final.get("targets") or []) if isinstance(tg, dict)]
    pct_unset = False
    for idx, tf in enumerate(fields.get("targets") or []):
        cp = (tf or {}).get("close_percent") or {}
        if cp.get("value") in (None, "") or cp.get("status") == EXTRACTED:
            continue
        pct = _dec(cp.get("value"))
        if pct is not None and pct == 0:
            # Placeholder zero: the shares were never set, so there is nothing to look for in the text. Informational
            # class counted apart (11z); check 11 stays for a genuinely unstated stored pct only.
            pct_unset = True
            continue
        # A stored pct the contract could not link is accepted only when the text carries the same number bare, next
        # to its own target price, and it collides with no other stored level; anything else stays an alarm.
        tp = _dec(((tf or {}).get("price") or {}).get("value"))
        if tp is None and idx < len(ft):
            tp = _dec(ft[idx].get("price"))
        if pct is not None and tp is not None and pct not in prices and _near_value(tokens, pct, tp):
            continue
        out.add("11")
    if pct_unset:
        out.add("11z")
    tvals = [tg.get("close_percent") for tg in (final.get("targets") or []) if isinstance(tg, dict)]
    pcts = [p for p in (_dec(v) for v in tvals) if p is not None]
    if tvals:
        if pcts and all(p == 0 for p in pcts):
            # Placeholder zeros: the shares were never set, so there is no sum to judge. Low-severity signal for the
            # linking gap only when the text still carries share-like numbers next to the targets.
            if any(_share_like(d) for d, _ in tokens):
                out.add("12c")
        elif len(pcts) == len(tvals) and pcts and sum(pcts) != Decimal(100):
            out.add("12a")
        elif 0 < len(pcts) < len(tvals):
            out.add("12b")
    entry, stop = _dec(final.get("entry")), _dec(final.get("stop_loss"))
    side = str(final.get("side") or "").strip().lower()
    eh = _dec(final.get("entry_high"))
    lo_e = hi_e = None
    if entry is not None:
        lo_e, hi_e = (min(entry, eh), max(entry, eh)) if eh is not None else (entry, entry)
    if entry is not None and stop is not None:
        if entry == stop:
            out.add("13a")
        else:
            # Range-aware: a LONG stop must sit below the whole entry zone, a SHORT stop above it.
            if side in ("long", "buy", "لونج", "شراء") and stop >= lo_e:
                out.add("13b")
            elif side in ("short", "sell", "شورت", "بيع") and stop <= hi_e:
                out.add("13b")
    if lo_e is not None and side in ("long", "buy", "لونج", "شراء", "short", "sell", "شورت", "بيع"):
        is_long = side in ("long", "buy", "لونج", "شراء")
        for tg in (final.get("targets") or []):
            if not isinstance(tg, dict):
                continue
            tp = _dec(tg.get("price"))
            if tp is None:
                continue
            if (is_long and tp < lo_e) or (not is_long and tp > hi_e):
                out.add("13c")
                break
    if prices:
        for m in re.finditer(r"[1-9]\d{0,2}(?:,\d{3})+(?:\.\d+)?", t):
            grouped = _dec(m.group(0).replace(",", ""))
            if grouped is None:
                continue
            if any(grouped == p * 1000 or p == grouped * 1000 for p in prices):
                out.add("14")
                break
    if prices:
        # Check 15 (flag-only): a plain no-comma text number n with a stored price p where p == n*1000 or n == p*1000, and n
        # itself is not a stored price. Percent figures, labels (tp1, e2), leverage (20x) and k/m figures are skipped.
        plain = ste._LABEL.sub(" ", ste._PCT.sub(" ", t))
        for m in ste._NUM.finditer(plain):
            token = m.group(1)
            if "," in token or m.group(2) or m.group(0).endswith("x"):
                continue
            if re.match(r"\s[kmx](?!\w)", plain[m.end():m.end() + 3], re.I):   # "65 k", "20 x" with a space
                continue
            n = ste._to_decimal(token)
            if n is None or n in prices:
                continue
            if any(n == p * 1000 or p == n * 1000 for p in prices):
                out.add("15")
                break
    return out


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
        flags = _receipt_flags(raw_text, md, _dec=_dec, re=re, ste=ste, RECORD_KEY=RECORD_KEY, NON_SIGNAL=NON_SIGNAL, EXTRACTED=EXTRACTED)
        if flags is None:
            no_record += 1
            continue
        for code in flags:
            hits[code].append(rid)

    def _ids(code: str) -> str:
        ids = hits[code]
        shown = ", ".join(str(i) for i in ids[:12])
        return shown + (f" +{len(ids) - 12}" if len(ids) > 12 else "") if ids else "-"

    out = [f"فجوة verify (قراءة فقط): آخر {days} يومًا، حد {limit} إيصالًا", f"فُحص {len(rows)} | بلا سجل ai_routing: {no_record}"]
    for code, name, label in _GAP_CHECKS:
        out.append(f"{code} {name} ({label}): {len(hits[code])} | إيصالات: {_ids(code)}")
    out.append("«كم منها خطأ فعلًا» يحتاج مراجعة بشرية لعينة ولا يُحسب آليًا. الفحصان 4 و11 حدان أدنى (لا تُحفظ عبارات الدليل).")
    return "\n".join(out)


def verify_sample(session, check: str, n: int = 10, days: int = 7, scan_limit: int = 500) -> str:
    """Read-only receipt sampling for the owner admin chat. Numbers only: id, stored values, the numbers found in
    the original text (no words, no quotes), and the alarm reason. No logging, no storage, no user text. `norecord`
    lists receipts without an ai_routing record (id, status, reject reason, created date only)."""
    import re
    from datetime import datetime, timedelta, timezone
    from decimal import Decimal
    from capitalguard.infrastructure.db.models.historical_forwarding import HistoricalForwardReceipt
    from capitalguard.application.services import single_truth_extraction as ste
    from capitalguard.application.services.historical_ai_shadow import RECORD_KEY
    from capitalguard.application.services.historical_ai_routing import NON_SIGNAL
    from capitalguard.application.services.extraction_contract import EXTRACTED

    codes = [c for c, _, _ in _GAP_CHECKS] + ["norecord"]
    if check not in codes:
        return "فحص غير معروف. المتاح: " + ", ".join(codes)
    n = max(1, min(int(n), 20))
    days = max(1, min(int(days), 30))
    scan_limit = max(1, min(int(scan_limit), 500))
    since = datetime.now(timezone.utc) - timedelta(days=days)
    rows = (
        session.query(
            HistoricalForwardReceipt.id, HistoricalForwardReceipt.raw_text, HistoricalForwardReceipt.metadata_json,
            HistoricalForwardReceipt.created_at, HistoricalForwardReceipt.validation_status, HistoricalForwardReceipt.rejection_reason,
        )
        .filter(HistoricalForwardReceipt.created_at >= since)
        .order_by(HistoricalForwardReceipt.id.asc())
        .limit(scan_limit)
        .all()
    )

    def _dec(v):
        try:
            return Decimal(str(v))
        except Exception:
            return None

    def _spread(ids, k):
        if len(ids) <= k:
            return ids
        if k == 1:
            return [ids[0]]
        return sorted({ids[round(i * (len(ids) - 1) / (k - 1))] for i in range(k)})

    if check == "norecord":
        misses = [(r[0], r[3], r[4], r[5]) for r in rows if not ((r[2] or {}).get(RECORD_KEY))]
        picked = _spread([m[0] for m in misses], n)
        by_id = {m[0]: m for m in misses}
        out = [f"إيصالات بلا سجل ai_routing: {len(misses)} في آخر {days} يومًا (فحص {len(rows)}). عينة {len(picked)} موزعة على المعرّفات:"]
        for rid in picked:
            _, created, status, reason = by_id[rid]
            out.append(f"إيصال {rid} | حالة {status or '-'} | سبب {reason or '-'} | أُنشئ {created}")
        return "\n".join(out)

    flagged = []
    for rid, raw_text, md, created, status, reason in rows:
        flags = _receipt_flags(raw_text, md, _dec=_dec, re=re, ste=ste, RECORD_KEY=RECORD_KEY, NON_SIGNAL=NON_SIGNAL, EXTRACTED=EXTRACTED)
        if flags and check in flags:
            flagged.append((rid, raw_text, md, created))
    picked = _spread([f[0] for f in flagged], n)
    by_id = {f[0]: f for f in flagged}
    label = next(lbl for c, _, lbl in _GAP_CHECKS if c == check)
    out = [f"عينة فحص {check} ({label}): {len(flagged)} مصابًا في آخر {days} يومًا (فحص {len(rows)}). عينة {len(picked)} موزعة على المعرّفات، أرقام فقط:"]
    for rid in picked:
        _, raw_text, md, created = by_id[rid]
        rec = (md or {}).get(RECORD_KEY) or {}
        final = rec.get("final_reading") or {}
        stored: list[str] = []
        for k in ("entry", "entry_high", "stop_loss"):
            v = _dec(final.get(k))
            if v is not None:
                stored.append(f"{k}={v}")
        for i, tg in enumerate(final.get("targets") or [], 1):
            if isinstance(tg, dict):
                p, pc = _dec(tg.get("price")), _dec(tg.get("close_percent"))
                stored.append(f"tp{i}={p}{('/' + str(pc) + '%') if pc is not None else ''}")
        nums = []
        seen = set()
        for m in ste._NUM.finditer(raw_text or ""):
            d = ste._to_decimal(m.group(1))
            if d is not None and d not in seen:
                seen.add(d)
                nums.append(d)
        nums_txt = ", ".join(str(x) for x in nums[:40])
        out.append(f"إيصال {rid} | {created} | مخزن: {'; '.join(stored) or '-'} | أرقام النص: {nums_txt or '-'} | السبب: {check} {label}")
    return "\n".join(out)


Q9_SIGNAL_UNAVAILABLE = "إشارة ق-9 غير متاحة في دفعاتك."


def inspect_q9_signal_inputs(session, signal_id: int, *, actor_telegram_id: int) -> str:
    """One owned historical signal's current inputs; no replay, writes or use of source content."""
    import re

    from sqlalchemy import and_, func, select
    from sqlalchemy.orm import aliased
    from capitalguard.application.services.historical_market_replay_service import HistoricalMarketReplayService
    from capitalguard.application.services.simulation_completion_service import (
        INTERVAL, SimulationCompletionService, entry_rejected_clause,
    )
    from capitalguard.application.services.web_command_service import WebCommandService
    from capitalguard.infrastructure.db.models import (
        HistoricalForwardReceipt as Receipt, HistoricalImportBatch as Batch,
        HistoricalMessageRevision as Revision, HistoricalSignal as Signal,
        HistoricalSignalEvent as Event, HistoricalSignalEvidence as Evidence,
        HistoricalSignalMaterialization as Materialization,
    )

    # G5's original materialization ties the signal to its immutable source revision.
    # The revision's exact receipt has the authenticated forwarding Core user (not a
    # displayed analyst). Do not infer ownership from another receipt sharing evidence.
    root = aliased(Materialization)
    root_count = select(func.count(root.id)).where(
        root.signal_id == Signal.id, root.related_materialization_id.is_(None),
    ).correlate(Signal).scalar_subquery()
    last_event = select(Event.event_timestamp).where(Event.signal_id == Signal.id).order_by(
        Event.event_timestamp.desc(), Event.id.desc(),
    ).limit(1).correlate(Signal).scalar_subquery()

    with session.no_autoflush:
        owner = WebCommandService().require_owner(session, actor_telegram_id)
        signal = session.execute(
            select(Signal.id, Signal.asset, Signal.side, Signal.entry, Signal.market,
                   Signal.decision_timestamp, last_event.label('latest_event'),
                   entry_rejected_clause(Signal.id).label('entry_rejected'))
            .join(Evidence, Evidence.id == Signal.evidence_id)
            .join(Batch, Batch.id == Evidence.batch_id)
            .join(Materialization, and_(Materialization.signal_id == Signal.id,
                                       Materialization.evidence_id == Evidence.id,
                                       Materialization.related_materialization_id.is_(None)))
            .join(Revision, and_(Revision.id == Materialization.revision_id, Revision.evidence_id == Evidence.id))
            .join(Receipt, and_(Receipt.id == Revision.receipt_id, Receipt.batch_id == Batch.id,
                                Receipt.evidence_id == Evidence.id))
            .where(Signal.id == signal_id, root_count == 1, Batch.requested_by_user_id == owner.id,
                   Receipt.forwarding_user_id == owner.id)
        ).one_or_none()
        if signal is None:
            return Q9_SIGNAL_UNAVAILABLE

    def label(value, pattern):
        text = str(value or "").upper()
        return text if re.fullmatch(pattern, text, flags=re.ASCII) else "غير متاح"

    # No transient per-request series override and no provider call: this is current policy,
    # not evidence for the series historically fetched by an earlier (rolled back) attempt.
    replay = HistoricalMarketReplayService
    primary = signal.market or replay._assumed_market_policy()
    decision = replay._utc(signal.decision_timestamp).isoformat()
    last_event = replay._utc(signal.latest_event).isoformat() if signal.latest_event is not None else "لا حدث مثبت"
    return "\n".join((
        f"ق-9 #{signal.id} | قراءة المدخلات الحالية فقط",
        f"الأصل: {label(signal.asset, r'[A-Z0-9/_-]{1,40}')} | رمز المزود: {label(replay._provider_symbol(signal), r'[A-Z0-9]{1,40}')} | الاتجاه: {label(signal.side, r'LONG|SHORT')}",
        f"الدخول المحفوظ: {signal.entry if signal.entry is not None else 'غير متاح'} | وقت القرار UTC: {decision}",
        f"السوق المحفوظ: {label(signal.market, r'[A-Z0-9 _-]{1,32}') if signal.market else 'غير محدد'} | سلسلة ق-9 الأساسية الآن: {label(primary, r'[A-Z0-9 _-]{1,32}') if primary else 'MARKET_UNPROVEN'} | الفاصل: {INTERVAL}",
        f"يسمح بالرجوع إلى SPOT عند غياب بيانات FUTURES: {'نعم' if SimulationCompletionService._allows_spot_fallback(signal, primary) else 'لا'}",
        f"وقت آخر حدث مثبت UTC: {last_event}",
        *(('حالة ق-9: رفض نهائي للدخول غير المعقول، بلا صفقة أو نتيجة تداول.',) if signal.entry_rejected else ()),
        "هذه ليست سلسلة الجلب السابقة ولا شمعة الرفض الأصلية. الرفض لا يحفظ شمعة المقارنة. لم يُطلب سعر أو تُعد محاكاة أو يُعدّل سجل.",
    ))
