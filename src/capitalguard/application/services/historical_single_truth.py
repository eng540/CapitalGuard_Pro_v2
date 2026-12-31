"""Live wiring of the single-truth reader into historical intake (owner directive 2026-11-30).

Enabled only by HISTORICAL_AI_ROUTING_MODE=SINGLE_TRUTH (the rollback flag: any other value keeps the existing path).
The AI reading is the only record. The checker (single_truth_extraction) verifies it and re-asks the AI; nothing from the
local parser is merged or compared. Provider failure = pending (the existing retry queue), never parser values."""
from __future__ import annotations

import logging
import os
from decimal import Decimal
from typing import Any, Awaitable, Callable, Optional

log = logging.getLogger(__name__)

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
    "SIDE_INFERRED": "الاتجاه مستنتج من ترتيب الأسعار ولم يُذكر صراحة في الرسالة؛ غير قابل للتفعيل",
    "MARKET_NOT_STATED": "السوق (سبوت/فيوتشر) غير مذكور في الرسالة",
    "ORDER_TYPE_NOT_STATED": "نوع الطلب غير مذكور في الرسالة",
    "ORDER_TYPE_DROPPED": "نوع الطلب المعلن في الرسالة لم تحمله القراءة",
    "GEOMETRY": "ترتيب الدخول والوقف والأهداف لا يطابق الاتجاه",
    "TARGET_ORDER": "ترتيب الأهداف غير متدرج",
    "DUPLICATE_ENTRY": "مستويا دخول بالسعر نفسه",
    "PCT_SUM": "مجموع النسب المذكورة لا يساوي 100",
    "PCT_NOT_IN_EVIDENCE": "نسبة الإغلاق لا تظهر في الدليل الحرفي من الرسالة",
    "PARTIAL_TARGET_PCTS": "نسب إغلاق الأهداف مذكورة لبعض الأهداف فقط؛ لم يُفترض توزيع للباقي",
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
            raise S.AiProviderError("reader_disabled", transient=False)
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


def entry_levels_from_entries(entries: Any) -> list:
    """Saved Single-Truth `entries` -> the reading.entry_levels shape G5 reads:
    every priced level in written order with its stated weight (pct) or None.
    A zone range (price_to) or a single entry is not a ladder; nothing is
    completed locally — an absent weight stays None."""
    if not isinstance(entries, list) or len(entries) < 2:
        return []
    out = []
    for e in entries:
        if not isinstance(e, dict) or e.get("price") in (None, "") or e.get("price_to") not in (None, ""):
            return []
        weight = e.get("weight_pct", e.get("weight", e.get("pct")))
        out.append({"price": _plain_num(e.get("price")),
                    "weight_pct": _plain_num(weight) if weight not in (None, "") else None})
    return out


def _data(reading: S.Reading) -> dict[str, Any]:
    first = reading.entries[0]["price"] if reading.entries else None
    # A target without a price keeps its position with price None; dropping
    # it would renumber TP3 into TP2.
    targets = [{"price": t["price"], "close_percent": float(t["pct"]) if t.get("pct") is not None else None} for t in reading.targets]
    data: dict[str, Any] = {"asset": reading.asset, "side": reading.side, "entry": first, "stop_loss": reading.stop_loss, "targets": targets,
                            "side_source": reading.side_source, "reading_source": "single_truth"}
    if reading.market:
        data["market"] = reading.market
    if getattr(reading, "order_type", None):
        data["order_type"] = reading.order_type
    if reading.leverage:
        data["leverage"] = reading.leverage
    _levels = entry_levels_from_entries(
        [{"price": e.get("price"), "price_to": e.get("price_to"), "pct": e.get("pct")} for e in reading.entries])
    if _levels:
        data["entry_levels"] = _levels
    if getattr(reading, "entry_weights_conflicting", False):
        data["entry_weights_conflicting"] = True
    note = entry_note(reading)
    if note:
        data["entry_note"] = note
    return {k: v for k, v in data.items() if v is not None and v != []}


def _plain_num(v: Any) -> Optional[str]:
    """Plain decimal string (no 1E+2) for JSON records."""
    if v is None:
        return None
    try:
        return format(Decimal(str(v)), "f")
    except Exception:
        return str(v)


def _reading_json(r: Optional[S.Reading]) -> Optional[dict]:
    if r is None:
        return None
    d = _data(r)
    return {"asset": d.get("asset"), "side": d.get("side"), "entry": _plain_num(d.get("entry")),
            "stop_loss": _plain_num(d.get("stop_loss")),
            "targets": [_plain_num(t["price"]) for t in d.get("targets", [])],
            "target_levels": [{"price": _plain_num(t["price"]), "price_to": _plain_num(t.get("price_to")), "pct": _plain_num(t.get("pct"))} for t in r.targets], "market": d.get("market"),
            "order_type": d.get("order_type"),
            "entry_high": (_plain_num(r.entries[0]["price_to"]) if r.entries and r.entries[0].get("price_to") is not None else None),
            **({"entry_levels": d["entry_levels"]} if d.get("entry_levels") else {}),
            **({"entry_weights_conflicting": True} if d.get("entry_weights_conflicting") else {}),
            "leverage": d.get("leverage"), "stop_close": r.stop_close}


def _partial_reasons(r, reasons: list) -> list:
    out = []
    if r is None:
        return out
    codes = {c for c, _ in reasons}
    if not r.asset:
        out.append("asset_missing")
    if not r.side:
        out.append("direction_conflicting" if "SIDE_AMBIGUOUS" in codes else "direction_missing")
    if any(t.get("price") is None for t in r.targets):
        out.append("target_price_missing")
    return out


def _record(out: S.Outcome, needs_review: bool, reasons: list) -> dict[str, Any]:
    r = out.reading
    return {"mode": RECORD_MODE, "needs_review": needs_review, "attempts": out.attempts, "status": out.status,
            "message_kind": r.kind if r else None,
            "partial_reasons": _partial_reasons(r, reasons),
            "reader_route": (r.raw.get("_reader_route") if r and isinstance(r.raw, dict) else None),
            "reasons": [{"code": c, "field": f} for c, f in reasons],
            "reading": _reading_json(r), "entry_note": entry_note(r) if r else None, "side_source": r.side_source if r else None, "entry_kind": r.entry_kind if r else None,
            "entries": [{"price": _plain_num(e["price"]), "price_to": _plain_num(e["price_to"]),
                         "pct": _plain_num(e["pct"])} for e in (r.entries if r else [])]}


async def route_text_single_truth(text: str, ai_call: Optional[Callable], user_id: int = 0, max_reasks: int = 2, **reader_kw):
    """-> (RoutingDecision, record). The decision shape is the existing one, so staging, retry queue and card code are unchanged."""
    if ai_call is None:
        return RoutingDecision(PROVIDER_FAILURE, False, "UNPARSED", "single_truth", {}, "AI_NOT_CONFIGURED"), None
    out = await S.read_single_truth(text, ai_call, max_reasks=max_reasks, **reader_kw)
    if out.status == S.PENDING and out.reading is not None and out.reading.kind == "SIGNAL":
        # A failed re-read does not erase the partial reading already saved:
        # it settles named for review instead of as a provider failure.
        reasons = [(f.code, f.field) for f in out.failures]
        return (RoutingDecision(AI_PARSED, False, "PARTIAL", "single_truth", _data(out.reading),
                                "SINGLE_TRUTH_REVIEW"), _record(out, True, reasons))
    if out.status == S.PENDING:
        # A genuine provider outage goes to the bounded retry queue; a disabled reader gets a visible honest state.
        if isinstance(out.error, str) and out.error.startswith("rate_limited:"):
            from dataclasses import replace as _replace
            try:
                hint = float(out.error.split(":", 1)[1])
            except ValueError:
                hint = None
            decision = RoutingDecision(PROVIDER_FAILURE, False, "UNPARSED", "single_truth", {},
                                       "AI_PROVIDER_RATE_LIMITED")
            return _replace(decision, retry_after_seconds=hint), None
        failure = "SINGLE_TRUTH_READER_DISABLED" if out.error == "reader_disabled" else "SINGLE_TRUTH_PENDING"
        return RoutingDecision(PROVIDER_FAILURE, False, "UNPARSED", "single_truth", {}, failure), None
    if out.status == S.NOT_SIGNAL:
        return RoutingDecision(NON_SIGNAL, False, "UNPARSED", "single_truth", {}, "AI_NO_SIGNAL"), None
    reading = out.reading
    if reading is None:
        # unreadable after the re-asks: pending retry, never a guess from the parser
        return RoutingDecision(PROVIDER_FAILURE, False, "UNPARSED", "single_truth", {}, "SINGLE_TRUTH_UNREADABLE"), None
    if reading.kind != "SIGNAL":
        _has_plan = bool(reading.entries or reading.stop_loss is not None or reading.targets)
        if _has_plan:
            # Non-signal kind beside plan fields: conflict, stays in the
            # denominator named; never proof of exclusion.
            reasons = [(f.code, f.field) for f in out.failures]
            record = _record(out, True, reasons)
            record["partial_reasons"] = list(dict.fromkeys(record["partial_reasons"] + ["message_kind_plan_conflict"]))
            return (RoutingDecision(NON_SIGNAL, False, "PARTIAL", "single_truth", _data(reading),
                                    "MESSAGE_KIND_PLAN_CONFLICT"), record)
        if reading.kind in ("UPDATE", "CLOSED_REPORT", "ANALYSIS", "TEST", "SHOWCASE", "TARGET_HIT") and not any(getattr(f, "blocking", True) for f in out.failures):
            # No independent plan: proven out of scope, excluded named.
            reasons = [(f.code, f.field) for f in out.failures]
            record = _record(out, False, reasons)
            record["excluded_reason"] = "MESSAGE_KIND_" + reading.kind + "_NO_PLAN"
            return RoutingDecision(NON_SIGNAL, False, "UNPARSED", "single_truth", {}, "AI_NO_SIGNAL"), record
        if reading.kind == "ANALYSIS" and out.status == S.NEEDS_REVIEW:
            # the message holds plan words but every reading said non-signal: review with the reason, never a signal card
            data = _data(reading)
            reasons = [(f.code, f.field) for f in out.failures]
            return RoutingDecision(NON_SIGNAL, False, "PARTIAL", "single_truth", data, "SINGLE_TRUTH_REVIEW"), _record(out, True, reasons)
        # UPDATE / RESULT / clean NOT_SIGNAL: never staged as a new signal, whatever values they carry.
        # A reading rejected by evidence verification keeps its own code:
        # it is not a genuine no-signal answer.
        code = "SINGLE_TRUTH_REVIEW" if any(getattr(f, "blocking", True) for f in out.failures) else "AI_NO_SIGNAL"
        return RoutingDecision(NON_SIGNAL, False, "UNPARSED", "single_truth", {}, code), None
    data = _data(reading)
    reasons = [(f.code, f.field) for f in out.failures]
    status = out.status
    if reading.side_source == S.SIDE_INFERRED:
        # an inferred side is shown as inferred, forced to review and never activatable
        status = S.NEEDS_REVIEW
        reasons.append(("SIDE_INFERRED", "side"))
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
    if isinstance(record, dict) and record.get("mode") == "AI_FIRST":
        from capitalguard.application.services.historical_ai_first_adapter import review_reason_lines
        return review_reason_lines(record)
    if not isinstance(record, dict) or record.get("mode") != RECORD_MODE:
        return []
    # Only a field with a known Arabic name is named beside its reason; the
    # stored field name itself is internal vocabulary and stays off the card.
    field_ar = {"asset": "الأصل", "side": "الاتجاه", "entry": "الدخول", "entry_high": "أعلى نطاق الدخول",
                "stop_loss": "وقف الخسارة", "targets": "الأهداف", "leverage": "الرافعة", "market": "السوق",
                "order_type": "نوع الطلب", "stop_close": "شرط الوقف"}
    lines, seen = [], set()
    for r in record.get("reasons") or []:
        code, fld = str(r.get("code")), str(r.get("field"))
        text = REASON_AR.get(code)
        if text and (code, fld) not in seen:
            seen.add((code, fld))
            label = field_ar.get(fld.split("[")[0])
            lines.append(f"{text} ({label})" if label else text)
    return lines


def entry_note_from_record(record: Any) -> Optional[str]:
    return record.get("entry_note") if isinstance(record, dict) and record.get("mode") == RECORD_MODE else None


def single_truth_record(session: Any, receipt_id: Any, receipt_model: Any, *, correction_draft=None) -> Optional[dict]:
    """The stored single-truth record of a receipt, or None (other modes, missing receipt, any error)."""
    try:
        if not receipt_id:
            return None
        receipt = session.get(receipt_model, int(receipt_id))
        if correction_draft is not None:
            # This private, per-request record wins only in its own simulation. Never expose
            # it through the ordinary forward/dedup reader or fall back to the author's reading.
            from .historical_confirmed_correction import CORRECTION_KIND, source_binding
            chain = correction_draft.evidence_chain_json or {}
            link = chain.get("original_source") or {}
            binding = source_binding(receipt)
            record = chain.get("confirmed_reading") or {}
            if (binding and all(link.get(k) == v for k, v in binding.items())
                    and correction_draft.draft_kind == CORRECTION_KIND and correction_draft.status == "ACCEPTED"
                    and correction_draft.revision_id == link.get("revision_id")
                    and receipt.batch_id == link.get("batch_id")
                    and receipt.forwarding_user_id == correction_draft.reviewed_by_user_id == link.get("user_id")
                    and record.get("mode") == "CORRECTED_DRAFT" and record.get("needs_review") is False):
                return record
            return None
        rec = dict(getattr(receipt, "metadata_json", None) or {}).get("ai_routing")
        if isinstance(rec, dict) and rec.get("mode") == RECORD_MODE:
            return rec
        from capitalguard.application.services.historical_ai_first_adapter import authoritative_receipt, authoritative_record
        # LOCAL_FALLBACK frozen 2026-12-22 19:52: never a reading decision.
        if isinstance(rec, dict) and authoritative_receipt(receipt) and rec.get("mode") in {"AI_FIRST", "SHADOW"}:
            return authoritative_record(rec, getattr(receipt, "raw_text", None) or "")
        if not (isinstance(rec, dict) and rec.get("mode") in ("AI_FIRST", "SHADOW")):
            # Names only: says why no AI reading was available for this receipt.
            log.warning("AI reading not consumed: receipt_id=%s record=%s mode=%s", receipt_id,
                        "missing" if rec is None else type(rec).__name__,
                        str(rec.get("mode"))[:16] if isinstance(rec, dict) else "-")
        if isinstance(rec, dict) and rec.get("mode") in ("AI_FIRST", "SHADOW"):
            # An AI-first record whose every price was found in the message text is consumed as the one reading
            # (historical_ai_first_adapter); anything else stays on the review path with named reasons.
            from capitalguard.application.services.historical_ai_first_adapter import adapt
            raw = getattr(receipt, "raw_text", None)
            if raw:
                out = adapt(rec, raw)
                if out is None:
                    # Names only, never values: says which check kept the AI reading off the replay path.
                    try:
                        from capitalguard.application.services.historical_ai_first_adapter import blockers
                        log.warning("AI reading not consumed: receipt_id=%s mode=%s blockers=%s", receipt_id, str(rec.get("mode"))[:16],
                                    [f"{c}:{str(f)[:24]}" for c, f in blockers(rec, raw)][:10])
                    except Exception as exc:
                        log.warning("AI reading diagnostic skipped: error_type=%s", type(exc).__name__)
                return out
            log.warning("AI reading not consumed: receipt_id=%s no_raw_text", receipt_id)
        return None
    except Exception as exc:
        log.warning("AI reading not consumed: receipt_id=%s error_type=%s", receipt_id, type(exc).__name__)
        return None


_REQUIRED = ("asset", "side", "entry", "stop_loss", "targets")


def assumed_market(default_market: Optional[str] = None) -> Optional[str]:
    """One policy check for projection, auto-progress and direct G5. The switch OFF never invents a market."""
    from capitalguard.config import settings
    if not getattr(settings, "HISTORICAL_ASSUMED_MARKET_REPLAY_ENABLED", False):
        return None
    return str(default_market or getattr(settings, "HISTORICAL_ASSUMED_MARKET", "FUTURES") or "FUTURES").strip().upper()


def _entry_weights_only_review(record: dict) -> bool:
    """An already-saved record whose only review reasons are entry-weight
    conflicts: prices were proven, so the path runs and only official
    money is blocked (flagged entry_weights_conflicting). Any other reason,
    a partial reason, or an inferred side keeps the review block."""
    reasons = record.get("reasons") or []
    levels = (record.get("reading") or {}).get("entry_levels") or entry_levels_from_entries(record.get("entries"))
    return bool(
        record.get("needs_review") and reasons and len(levels) >= 2
        and not record.get("partial_reasons")
        and record.get("side_source") != S.SIDE_INFERRED
        and all(isinstance(x, dict) and S.entry_weight_failure(x.get("code"), x.get("field"))
                for x in reasons))


def projection_from_record(record: dict, base: dict, default_market: Optional[str]) -> dict:
    """The semantic projection of a single-truth receipt: the AI reading is the canonical record. The text/image candidate
    rows stay as evidence only; they can neither override a value nor create a conflict. Format-only operator."""
    r = record.get("reading") or {}
    canonical = {"asset": r.get("asset"), "direction": r.get("side"), "side": r.get("side"), "entry": r.get("entry"),
                 "stop_loss": r.get("stop_loss"), "targets": list(r.get("targets") or []), "leverage": r.get("leverage")}
    if r.get("entry_high"):
        canonical["entry_high"] = r["entry_high"]
    _levels = r.get("entry_levels") or entry_levels_from_entries(record.get("entries"))
    if _levels:
        canonical["entry_levels"] = _levels
    weights_only = _entry_weights_only_review(record)
    if (r.get("entry_weights_conflicting") or weights_only
            or (record.get("structured_review") or {}).get("entry_weights_conflicting")):
        canonical["entry_weights_conflicting"] = True
    if r.get("stop_close"):
        canonical["stop_close"] = r["stop_close"]
    missing = [k for k in _REQUIRED if not canonical.get(k)]
    explicit = r.get("market")
    from capitalguard.interfaces.telegram.leverage_text import valid_leverage
    has_lev = valid_leverage(r.get("leverage")) is not None   # AI reading: integer 1..125 only
    inferred = (not explicit) and has_lev   # owner rule: leverage without a stated market means FUTURES
    market = explicit or ("FUTURES" if inferred else assumed_market(default_market))
    canonical["market"] = market
    resolution = {"value": market, "source": "EXPLICIT" if explicit else ("INFERRED_FROM_LEVERAGE" if inferred else ("POLICY_DEFAULT" if market else None))}
    corrected = record.get("mode") == "CORRECTED_DRAFT"
    if corrected and explicit:
        resolution["source"] = "USER_CONFIRMED"
        canonical["market_source"] = "USER_CONFIRMED"
    if str(explicit or "").upper() == "SPOT" and has_lev:
        resolution["note"] = "SPOT_WITH_LEVERAGE"
    if explicit and not corrected:
        resolution["stated_in"] = "TEXT"
    if market is None:
        missing.append("market")
    # A provisional reading (complete, only unmatched to the text) is simulated and labelled, never blocked.
    # Likewise an entry-weight conflict alone: path runs, money blocked by flag.
    status = "INCOMPLETE" if missing else ("AMBIGUOUS" if (record.get("needs_review") and not record.get("provisional") and not weights_only) else "SUCCESS")
    out = dict(base)
    evidence = {k: [dict(e, final_semantic_status=status) for e in v] for k, v in (base.get("field_evidence") or {}).items()}
    out.update({"status": status, "canonical": canonical, "field_evidence": evidence, "missing_fields": missing,
                "unspecified_fields": [], "conflicting_fields": [], "market_resolution": resolution, "reading_source": "user_corrected" if corrected else "single_truth",
                "reading_needs_review": bool(record.get("needs_review")) and not weights_only, "reading_provisional": bool(record.get("provisional"))})
    if record.get("authoritative_projection"):
        structure = record.get("structured_review") or {}
        conflicts = [field for _, field in (structure.get("issues") or []) if field not in {"text"}]
        out.update({"reading_source": record["reading_source"], "structured_review": structure,
                    "conflicting_fields": list(dict.fromkeys(conflicts))})
        market_issues = {code for code, field in structure.get("issues") or [] if field == "market"}
        if "MARKET_NOT_CARRIED" in market_issues:
            # Named hold (reviewer HOLD 2 2026-12-29): the post states a
            # market the reading did not carry, so neither the assumed-
            # market default nor a leverage inference may stand in for it
            # and the projection never succeeds on a possibly wrong series.
            out["canonical"]["market"] = None
            out["market_resolution"] = {"value": None, "source": "NOT_CARRIED"}
            if out["status"] == "SUCCESS":
                out["status"] = "AMBIGUOUS"
            out["reading_needs_review"] = True
            out["reading_provisional"] = False
        elif "MARKET_CONFLICT" in market_issues:
            # Named conflict evidence only: the AI reading's market stays the
            # canonical value (never dropped or replaced by a template); the
            # review status above already holds the record for review.
            out["market_resolution"] = {"value": out["canonical"].get("market"), "source": "CONFLICT"}
    out.pop("asset_source_issue", None)
    return out
