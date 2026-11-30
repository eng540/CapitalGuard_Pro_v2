"""Live wiring of the single-truth reader into historical intake (owner directive 2026-11-30).

Enabled only by HISTORICAL_AI_ROUTING_MODE=SINGLE_TRUTH (the rollback flag: any other value keeps the existing path).
The AI reading is the only record. The checker (single_truth_extraction) verifies it and re-asks the AI; nothing from the
local parser is merged or compared. Provider failure = pending (the existing retry queue), never parser values."""
from __future__ import annotations

import os
from decimal import Decimal
from typing import Any, Awaitable, Callable, Optional

from capitalguard.application.services import single_truth_extraction as S
from capitalguard.application.services.historical_ai_routing import (
    AI_PARSED, NON_SIGNAL, PROVIDER_FAILURE, RoutingDecision, _consistency_report)

MODE_ENV = "HISTORICAL_AI_ROUTING_MODE"
SINGLE_TRUTH = "SINGLE_TRUTH"
RECORD_MODE = "SINGLE_TRUTH"

REASON_AR = {
    "NO_EVIDENCE": "لم يُذكر نص الدليل الحرفي لقيمة من الرسالة",
    "VALUE_NOT_IN_EVIDENCE": "قيمة لا تظهر في عبارة الدليل (ربما رقم ترتيب أو نسبة)",
    "EVIDENCE_NOT_BOUND": "عبارة الدليل تحوي أرقاماً أخرى غير القيمة",
    "EVIDENCE_TOO_LONG": "عبارة الدليل أطول من اللازم",
    "MISSING": "حقل ناقص في القراءة",
    "SIDE_NOT_STATED": "الرسالة لا تذكر الاتجاه صراحة",
    "SIDE_AMBIGUOUS": "كلمات اتجاه متعارضة في الرسالة",
    "SIDE_EVIDENCE_MISMATCH": "الاتجاه لا يطابق كلمته في الرسالة",
    "SIDE_MISSING": "الاتجاه غير مذكور في الرسالة",
    "MARKET_NOT_STATED": "السوق (سبوت/فيوتشر) غير مذكور في الرسالة",
    "GEOMETRY": "ترتيب الدخول والوقف والأهداف لا يطابق الاتجاه",
    "TARGET_ORDER": "ترتيب الأهداف غير متدرج",
    "DUPLICATE_ENTRY": "مستويا دخول بالسعر نفسه",
    "PCT_SUM": "مجموع النسب المذكورة لا يساوي 100",
    "NOT_SIGNAL_SUSPECT": "الرسالة تحوي كلمات توصية لكن قُرئت كغير توصية",
    "SCHEMA": "تعذّر فهم رد القارئ",
    "ENGINE_INCONSISTENT": "فحص الأرقام الحسابي رفض القراءة",
}


def single_truth_live() -> bool:
    return (os.getenv(MODE_ENV) or "").strip() == SINGLE_TRUTH


def make_reader_call(user_id: int = 0) -> Optional[Callable]:
    """ai_call(text, feedback) -> reply dict for the checker. None when the AI service is not configured."""
    from capitalguard.application.services import single_truth_eval as ev
    if not os.getenv("AI_SERVICE_URL"):
        return None

    async def call(text: str, feedback: Optional[str]) -> dict:
        try:
            return await ev.call_reader(text, feedback)
        except ev.ReaderDisabled:
            raise S.AiProviderError("reader_disabled")
    return call


def _level_text(rows: list) -> str:
    parts = []
    for r in rows:
        p = f"{r['price']}" + (f"–{r['price_to']}" if r.get("price_to") is not None else "")
        parts.append(p + (f" ({int(r['pct'])}%)" if r.get("pct") is not None else ""))
    return "، ".join(parts)


def entry_note(reading: S.Reading) -> Optional[str]:
    """Display-only Arabic note when the message gave a ladder or a range. The engine simulates the FIRST written price."""
    if not reading.entries:
        return None
    first = reading.entries[0]
    if reading.entry_kind == "ZONE" or first.get("price_to") is not None:
        return f"نطاق دخول مذكور: {_level_text(reading.entries[:1])} — المحاكاة تستخدم السعر الأول ({first['price']})"
    if len(reading.entries) > 1:
        return f"مستويات دخول مذكورة: {_level_text(reading.entries)} — المحاكاة تستخدم المستوى الأول ({first['price']})"
    return None


def _data(reading: S.Reading) -> dict[str, Any]:
    first = reading.entries[0]["price"] if reading.entries else None
    targets = [{"price": t["price"], "close_percent": float(t["pct"]) if t.get("pct") is not None else 0.0} for t in reading.targets if t["price"] is not None]
    data: dict[str, Any] = {"asset": reading.asset, "side": reading.side, "entry": first, "stop_loss": reading.stop_loss, "targets": targets,
                            "side_source": reading.side_source, "reading_source": "single_truth"}
    if reading.market:
        data["market"] = reading.market
    if reading.leverage:
        data["leverage"] = reading.leverage
    note = entry_note(reading)
    if note:
        data["entry_note"] = note
    return {k: v for k, v in data.items() if v is not None and v != []}


def _record(out: S.Outcome, needs_review: bool, reasons: list) -> dict[str, Any]:
    r = out.reading
    return {"mode": RECORD_MODE, "needs_review": needs_review, "attempts": out.attempts, "status": out.status,
            "reasons": [{"code": c, "field": f} for c, f in reasons],
            "entry_note": entry_note(r) if r else None, "side_source": r.side_source if r else None, "entry_kind": r.entry_kind if r else None,
            "entries": [{"price": str(e["price"]), "price_to": str(e["price_to"]) if e["price_to"] is not None else None,
                         "pct": str(e["pct"]) if e["pct"] is not None else None} for e in (r.entries if r else [])]}


async def route_text_single_truth(text: str, ai_call: Optional[Callable], user_id: int = 0, max_reasks: int = 2):
    """-> (RoutingDecision, record). The decision shape is the existing one, so staging, retry queue and card code are unchanged."""
    if ai_call is None:
        return RoutingDecision(PROVIDER_FAILURE, False, "UNPARSED", "single_truth", {}, "AI_NOT_CONFIGURED"), None
    out = await S.read_single_truth(text, ai_call, max_reasks=max_reasks)
    if out.status == S.PENDING:
        return RoutingDecision(PROVIDER_FAILURE, False, "UNPARSED", "single_truth", {}, "SINGLE_TRUTH_PENDING"), None
    if out.status == S.NOT_SIGNAL:
        return RoutingDecision(NON_SIGNAL, False, "UNPARSED", "single_truth", {}, "AI_NO_SIGNAL"), None
    reading = out.reading
    if reading is None or reading.kind in ("UPDATE", "RESULT") and not reading.entries:
        # unreadable after the re-asks (or a non-plan kind with no values): pending retry, never a guess from the parser
        return RoutingDecision(PROVIDER_FAILURE, False, "UNPARSED", "single_truth", {}, "SINGLE_TRUTH_UNREADABLE"), None
    data = _data(reading)
    reasons = [(f.code, f.field) for f in out.failures]
    status = out.status
    if status == S.READ and data.get("entry") is not None and data.get("stop_loss") is not None and data.get("targets") and data.get("side") and data.get("asset"):
        report = _consistency_report(None, {k: data[k] for k in ("asset", "side", "entry", "stop_loss", "targets")})
        if report is None or not report.is_consistent:
            status = S.NEEDS_REVIEW
            reasons.append(("ENGINE_INCONSISTENT", "reading"))
        else:
            data["financial_consistency"] = {"is_consistent": True, "errors": [], "warnings": list(report.warnings)}
    if status == S.READ:
        return RoutingDecision(AI_PARSED, True, "PARSED", "single_truth", data), _record(out, False, reasons)
    return RoutingDecision(AI_PARSED, True, "PARTIAL", "single_truth", data, "SINGLE_TRUTH_REVIEW"), _record(out, True, reasons)


def review_reasons_ar(record: Any) -> list:
    """Specific Arabic lines for a stored record (display only)."""
    if not isinstance(record, dict) or record.get("mode") != RECORD_MODE:
        return []
    lines, seen = [], set()
    for r in record.get("reasons") or []:
        code, fld = str(r.get("code")), str(r.get("field"))
        text = REASON_AR.get(code)
        if text and (code, fld) not in seen:
            seen.add((code, fld))
            lines.append(f"{text} ({fld})")
    return lines


def entry_note_from_record(record: Any) -> Optional[str]:
    return record.get("entry_note") if isinstance(record, dict) and record.get("mode") == RECORD_MODE else None
