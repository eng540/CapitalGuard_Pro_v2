"""AI-first record -> the one reading the historical materialization path consumes (pure, no I/O).

Why: in AI_FIRST mode the gate that decides whether a staged forward becomes a replayable signal read the old rules
(regex) projection, so any message the rules parser could not fully read stayed "staged" for ever, even when the AI
reading was complete and every price was found in the message text. This module decides, from the stored record only,
whether the AI reading may be consumed, and why not when it may not.

A record qualifies only when ALL of these hold (each failure is a named reason shown on the card):
- it is an AI_FIRST record built from this exact message text (sha256 match),
- the routing outcome is AI_PARSED with no failure class, no conflict with the local parser and no gate removals,
- the only unresolved reason is a model-supplied close allocation (shown as an assumption, never used as a value),
- the asset is found in the message text (the side comes from the price order when no side word is written), and entry, stop and every target price are found in the text
  under their own role marker (extraction contract status EXTRACTED),
- the price geometry fits the side (LONG: stop < entry < targets ascending; SHORT: the mirror).
Allocations are never taken from the model: the reading carries target prices only, so the replay applies its own
default policy and the card says so.
"""
from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

AI_FIRST = "AI_FIRST"
EXTRACTED_STATUS = "EXTRACTED"
# SHADOW records (the AI reading stored beside the local parser) carry the same fields and extraction contract.
CONSUMABLE_MODES = frozenset({"AI_FIRST", "SHADOW"})
ADAPTED_FROM = "AI_FIRST_VERIFIED"
ALLOCATION_ONLY = frozenset({"allocation_model_inferred", "allocation_unknown_provenance"})

REASON_AR = {
    "NOT_AI_FIRST": "لا توجد قراءة ذكاء اصطناعي محفوظة لهذه الرسالة",
    "SOURCE_CHANGED": "نص الرسالة تغيّر عن النص الذي قُرئ",
    "OUTCOME": "القراءة لم تكتمل (قارئ الذكاء الاصطناعي لم يعطِ قراءة نهائية)",
    "FAILURE": "تعذّر إكمال القراءة",
    "AI_LOCAL_CONFLICT": "قراءة الذكاء الاصطناعي تعارض المحلل المحلي",
    "GATE_REMOVED": "قيمة لا تظهر في نص الرسالة (محفوظة ومعلَّمة للمراجعة، لم تُحذف)",
    "UNRESOLVED": "سبب غير محسوم في القراءة",
    "MISSING": "حقل ناقص",
    "CONFLICTING": "حقل متعارض",
    "NOT_IN_TEXT": "القيمة لا تظهر في نص الرسالة بدور واضح",
    "GEOMETRY": "ترتيب الدخول والوقف والأهداف لا يطابق الاتجاه",
    "NO_CONTRACT": "لا يوجد فحص مطابقة للنص",
    "UNREAD": "رقم في نص الرسالة لم تحمله القراءة (لم يُقرأ كل ما في المنشور)",
    "SHARES_NOT_CARRIED": "نسب الإغلاق المذكورة ناقصة الربط أو متعارضة أو تتجاوز 100%؛ المسار والإصابات يعملان ورقم المال محجوب دون تطبيع",
    "AI_UNVERIFIED": "قارئ الذكاء الاصطناعي لم يعطِ قراءة نهائية موثّقة",
    "AI_UNVERIFIED_FIELDS": "تعذّر التحقق من بعض الحقول في نص الرسالة",
    "STOP_CLOSE_UNRESOLVED": "شرط إغلاق شمعة الوقف غير مؤكد؛ لا يُعامل كوقف باللمس",
    "MULTI_ENTRY": "مستويات الدخول متعارضة هندسياً مع الوقف أو الدخول؛ لا تُشغَّل محاكاة بسعر واحد فقط",
    "UNREAD_ENTRY_LEVEL": "مستوى دخول مذكور في النص لم تحمله القراءة؛ لا تتقدم المحاكاة حتى يؤكد المحلل الخطة",
    "MARKET_NOT_CARRIED": "النص يصرّح بالسوق لكن القراءة لم تنقله؛ لا تتقدم المحاكاة على سوق مفترض حتى يؤكد المحلل السوق",
    "ENTRY_WEIGHTS_UNRESOLVED": "مستويات دخول متعددة بلا أوزان مذكورة؛ المسار والتفعيلات يعملان والعائد الإجمالي غير محسوم",
    "ENTRY_WEIGHTS_INVALID": "أوزان مستويات الدخول متعارضة أو تتجاوز 100%؛ المسار يعمل ورقم المال محجوب",
}

_FIELD_AR = {
    "stop_close": "شرط الوقف", "stop_close_frame": "إطار إغلاق الوقف", "asset": "الأصل", "side": "الاتجاه",
    "entry": "الدخول", "entry_high": "أعلى نطاق الدخول", "stop_loss": "وقف الخسارة", "targets": "الأهداف",
    "leverage": "الرافعة", "market": "السوق",
}

# Arabic meaning of every stored failure class that can reach a review card.
# The class itself is internal vocabulary (an ``AI_*`` code, or the mixed-case
# ``AiProviderError`` type name the routing layer records): it is named in
# Arabic here and never printed raw beside its own explanation.
_FAILURE_AR = {
    "AiProviderError": "خدمة قراءة الذكاء الاصطناعي كانت غير متاحة وقت المعالجة؛ الرسالة محفوظة ويمكن إعادة إرسالها لاحقًا",
    "AI_PROVIDER_UNAVAILABLE": "خدمة قراءة الذكاء الاصطناعي كانت غير متاحة وقت المعالجة؛ الرسالة محفوظة ويمكن إعادة إرسالها لاحقًا",
    "AI_AI_UNREACHABLE": "تعذّر الوصول إلى خدمة قراءة الذكاء الاصطناعي وقت المعالجة؛ الرسالة محفوظة ويمكن إعادة إرسالها لاحقًا",
    "AI_LLM_UNEXPECTED": "خدمة قراءة الذكاء الاصطناعي ردّت ردًا غير متوقع؛ الرسالة محفوظة ويمكن إعادة إرسالها لاحقًا",
    # No re-read promise here: scheduling is conditional on the retry flag and receipt eligibility,
    # neither of which this stored class alone proves. Busy + saved + resend, like the other classes.
    "AI_PROVIDER_RATE_LIMITED": "خدمة قراءة الذكاء الاصطناعي مشغولة مؤقتًا (حد الاستخدام)؛ الرسالة محفوظة ويمكن إعادة إرسالها لاحقًا",
    "AI_DEADLINE": "انتهت مهلة قراءة الذكاء الاصطناعي قبل اكتمالها؛ الرسالة محفوظة ويمكن إعادة إرسالها لاحقًا",
    "BAD_REPLY": "ردّ خدمة قراءة الذكاء الاصطناعي لم يكن قابلًا للفهم؛ الرسالة محفوظة ويمكن إعادة إرسالها لاحقًا",
    "AI_NOT_CONFIGURED": "قارئ الذكاء الاصطناعي غير مهيأ حاليًا؛ الرسالة محفوظة دون قراءة",
    "AI_MALFORMED_OUTPUT": "قراءة الذكاء الاصطناعي جاءت بصيغة غير صالحة فلم تُعتمد",
    "AI_EMPTY_READ": "قراءة الذكاء الاصطناعي جاءت فارغة فلم تُعتمد",
    "AI_MULTIPLE_SIGNALS": "الرسالة تحوي أكثر من خطة تداول؛ أرسل كل خطة في رسالة مستقلة",
    "AI_UNVERIFIED_FIELDS": "تعذّر التحقق من بعض حقول القراءة في نص الرسالة",
}


def _dec(value: Any) -> Optional[Decimal]:
    try:
        return Decimal(str(value).replace(",", "").strip())
    except (InvalidOperation, ValueError, TypeError):
        return None


def _geometry_ok(side: str, entry: Decimal, stop: Decimal, targets: list) -> bool:
    if not targets:
        return False
    if side == "LONG":
        return stop < entry < targets[0] and all(a <= b for a, b in zip(targets, targets[1:]))
    if side == "SHORT":
        return targets[0] < entry < stop and all(a >= b for a, b in zip(targets, targets[1:]))
    return False


# Contract decision (2026-12-29, historical adapter batch): an entry-leg
# blocker (MULTI_ENTRY) may only come from the AI reading's own contract --
# the reading declares a multi-level plan (entry_kind LADDER / entry_levels)
# that is incomplete or geometrically inconsistent (see
# historical_structured_review.source_review). A local entry-line template
# never generates the blocker and never reshapes levels: the AI alone
# interprets (owner 2026-12-22 19:52). But stated entry-level evidence the
# reading did not carry is a named hold (UNREAD_ENTRY_LEVEL, reviewer HOLD
# 2026-12-29): it supplies nothing, yet the record does not progress until
# the analyst confirms the plan. Any other number the reading did not carry
# stays named unread information (UNREAD / unused_number_lines). Likewise a
# market the text states but the reading did not carry is a named hold
# (MARKET_NOT_CARRIED, reviewer HOLD 2 2026-12-29, raised in source_review):
# the template never fills the market, and the assumed-market default --
# for a post that does not mention the market only -- may not stand in for
# a stated one.


def effective_text(record: Any, raw_text: Optional[str]) -> Optional[str]:
    """The text the reading was made from: the post plus, for a market entry (register D04), the system's entry line."""
    if isinstance(record, dict) and raw_text and isinstance(record.get("market_entry"), dict):
        from capitalguard.application.services.market_entry import augmented_text
        return augmented_text(raw_text, record["market_entry"])
    return raw_text


def blockers(record: Any, raw_text: Optional[str] = None) -> list:
    """List of (code, field) that stop the record from being consumed. Empty means it qualifies."""
    raw_text = effective_text(record, raw_text)
    from capitalguard.application.services.extraction_contract import EXTRACTED, unverified_price_fields
    from capitalguard.application.services.historical_ai_routing_record import raw_text_sha256

    if not isinstance(record, dict) or record.get("mode") not in CONSUMABLE_MODES:
        return [("NOT_AI_FIRST", "record")]
    out: list = []
    if raw_text is not None and record.get("raw_text_sha256") != raw_text_sha256(raw_text):
        out.append(("SOURCE_CHANGED", "text"))
    # A reading whose only problem is that the system's text check did not locate some price (outcome AI_UNVERIFIED,
    # class AI_UNVERIFIED_FIELDS) keeps the model's values (flag-only, owner 63130801): the unlocated fields are named
    # by GATE_REMOVED below, which is provisional-ok, so it is simulated and labelled instead of blocked.
    _flag_only = (record.get("outcome") == "AI_UNVERIFIED" and record.get("failure_class") == "AI_UNVERIFIED_FIELDS"
                  and bool((record.get("gate") or {}).get("unverified")))
    if record.get("outcome") != "AI_PARSED" and not _flag_only:
        out.append(("OUTCOME", str(record.get("outcome") or "-")))
    if record.get("failure_class") and not _flag_only:
        out.append(("FAILURE", str(record.get("failure_class"))))
    if record.get("outcome") == "PROVIDER_FAILURE":
        # The provider returned nothing, so there is no reading to list fields from. Naming "missing asset/side/entry"
        # here contradicted a card whose values came from an earlier reading of the same message.
        return out
    for name in record.get("conflicts") or []:
        out.append(("AI_LOCAL_CONFLICT", str(name)))
    gate = record.get("gate") or {}
    for name in gate.get("unverified") or []:
        out.append(("GATE_REMOVED", str(name)))
    for reason in record.get("unresolved_reasons") or []:
        if reason not in ALLOCATION_ONLY and not (reason == "AI_LOCAL_CONFLICT" and record.get("conflicts")):
            out.append(("UNRESOLVED", str(reason)))
    from capitalguard.application.services.historical_structured_review import source_review as _source_review
    _review = _source_review(record, raw_text or "")
    # Unread numbers are named information (UNREAD when cut off at the
    # decimal point, unused_number_lines otherwise): no entry-line template
    # promotes one into an entry leg or a MULTI_ENTRY blocker. That blocker
    # comes only from the reading's own contract via source_review below --
    # which also raises the UNREAD_ENTRY_LEVEL hold (a path issue, not
    # provisional-ok) when stated entry-level evidence is not carried, and
    # the MARKET_NOT_CARRIED hold when a stated market is not carried, so
    # adapt() never releases such a record for simulation.
    for _n in record.get("unread_numbers") or []:
        if str(_n).endswith("."):
            out.append(("UNREAD", "reading"))   # a price cut off at its decimal point holds no value: still named for review
    # Money-only issues (shares/entry weights) never block the price path.
    out.extend(_review.get("path_issues") or [])
    contract = record.get("contract")
    if not isinstance(contract, dict):
        out.append(("NO_CONTRACT", "contract"))
        return out
    for name in contract.get("missing") or []:
        out.append(("MISSING", str(name)))
    for name in contract.get("conflicting") or []:
        out.append(("CONFLICTING", str(name)))
    fields = contract.get("fields") or {}
    # The direction is determined by the price order (owner 50586535/50588191): a side word is not required. A stated
    # side that contradicts the text is still caught by contract["conflicting"], and the geometry check below blocks any
    # reading whose prices do not fit the side.
    f = fields.get("asset") or {}
    if f.get("value") is not None and f.get("status") != EXTRACTED:
        out.append(("NOT_IN_TEXT", "asset"))
    sf = fields.get("side") or {}
    side_word_found = bool((sf.get("source") or {}).get("span"))
    if sf.get("value") is not None and not side_word_found:
        # No WRITTEN word for the model's side in the text (inferred, or proven by the plan geometry). That is fine
        # only when the text names no side at all: a text that names the OPPOSITE side (e.g. says SHORT while the
        # model says LONG) is a contradiction, never price order.
        from capitalguard.application.services.extraction_contract import _find_side
        opposite = "SHORT" if str(sf.get("value")).upper() == "LONG" else "LONG"
        if _find_side(raw_text or "", opposite):
            out.append(("SIDE_CONTRADICTS_TEXT", "side"))
    for name in unverified_price_fields(contract):
        out.append(("NOT_IN_TEXT", str(name)))
    reading = record.get("final_reading") or {}
    for name in ("asset", "side", "entry", "stop_loss"):
        if reading.get(name) in (None, ""):
            out.append(("MISSING", name))
    if not [t for t in (reading.get("targets") or []) if isinstance(t, dict) and t.get("price") not in (None, "")]:
        out.append(("MISSING", "targets"))
    # Owner 63130801: a stop timeframe is never injected; it is only flagged. Two cases: the model read one the text
    # does not confirm (value withheld, named here), or the text states a frame-stop the model never read (stays
    # unread, named here).
    from capitalguard.application.services.stop_close_evidence import normalize_stop_close, stop_close_in_text, stop_frame_timeframe
    _tf = normalize_stop_close(reading.get("stop_close"))
    if raw_text and not _tf and stop_frame_timeframe(raw_text):
        out.append(("UNREAD", "stop_close_frame"))
    if not any(c in ("MISSING", "OUTCOME", "FAILURE", "NO_CONTRACT") for c, _f in out):
        # Geometry is always named when it conflicts (the routing layer no longer voids such a reading, D28b); it only
        # waits for a complete reading, so a missing value is not also called a geometry conflict.
        entry, stop = _dec(reading.get("entry")), _dec(reading.get("stop_loss"))
        targets = [_dec(t.get("price")) for t in reading.get("targets") or [] if isinstance(t, dict)]
        side = str(reading.get("side") or "").upper()
        if entry is None or stop is None or any(t is None for t in targets) or not _geometry_ok(side, entry, stop, targets):
            out.append(("GEOMETRY", "reading"))
    seen, unique = set(), []
    for item in out:
        if item not in seen:
            seen.add(item)
            unique.append(item)
    return unique


# Ordinary words that share a market word's spelling but state no market
# (reviewer note 2026-12-30): the verb "spot" takes an object ("spot the
# breakout"), "on the spot" is an idiom, and Arabic فوري/الفوري after an
# event noun means "instant" ("تنبيه فوري" an instant alert, "دخول فوري" an
# immediate entry), not the spot market. Only the clear statement forms
# count: Spot/سبوت (incl. "the spot market"), السوق الفوري/فوري as a market
# word, Futures (plural -- singular "future" is the future, not a market,
# except an explicit label value "Market: Future"), perp/perpetual, فيوتشر,
# عقود آجلة.
_SPOT_VERB_OBJECT = frozenset({
    "the", "a", "an", "this", "that", "these", "those", "it", "them",
    "him", "her", "us", "me", "you"})
_SPOT_VERB_BEFORE = frozenset({
    "to", "can", "could", "will", "would", "may", "might", "should",
    "please"})
_INSTANT_BEFORE = frozenset({
    "تنبيه", "التنبيه", "إشعار", "الإشعار", "اشعار", "الاشعار",
    "دخول", "الدخول", "تنفيذ", "التنفيذ", "رد", "الرد", "استجابة",
    "الاستجابة", "تفعيل", "التفعيل", "إغلاق", "الإغلاق", "اغلاق",
    "خروج", "الخروج", "تحديث", "التحديث", "إرسال", "الإرسال",
    "وصول", "الوصول", "تحويل", "التحويل", "دفع", "الدفع", "سحب",
    "السحب", "تأكيد", "التأكيد", "إلغاء", "الإلغاء", "متابعة",
    "المتابعة", "مراقبة", "المراقبة", "تحليل", "التحليل", "بشكل"})


def _neighbour_words(text: str, start: int, end: int) -> tuple[list[str], str]:
    before = re.findall(r"[^\W\d_]+", text[:start].lower())[-2:]
    after = re.match(r"[\s:：\-–—/()]*([^\W\d_]+)", text[end:].lower())
    return before, (after.group(1) if after else "")


def _spot_statement(text: str) -> bool:
    for match in re.finditer(r"(?<![\w])(spot|سبوت|الفوري|فوري)(?![\w])", text, re.IGNORECASE):
        before, after = _neighbour_words(text, match.start(), match.end())
        word = match.group(1).lower()
        if word == "spot":
            if after == "market":
                return True  # "the spot market": a stated market, not the verb
            if after in _SPOT_VERB_OBJECT or before[-1:] == ["the"] \
                    or (before and before[-1] in _SPOT_VERB_BEFORE):
                continue  # the verb / idiom, not the market
        elif word in ("فوري", "الفوري"):
            if before and before[-1] in _INSTANT_BEFORE:
                continue  # "instant", not the spot market
        return True
    return False


def market_statement(raw_text: Optional[str]) -> Optional[str]:
    """Evidence only: report explicit market words; two named markets stay a
    named conflict. This template never supplies, replaces, or drops the
    market of an AI reading -- the reading's market is the record, and a
    market absent from the reading stays absent (None), never invented."""
    text = raw_text or ""
    spot = _spot_statement(text)
    fut = re.search(r"\b(?:futures|future\s+contracts?|perps?|perpetual)\b|\bmarket\s*[:：\-–—=]\s*future\b(?![^\S\r\n]+(?:updates?|outlook|forecast|plans?|price|targets?)\b)|(?<=[A-Z0-9])_PERP\b|فيوتشر|(?<![\w])(?:ال)?عقود\s*(?:ال)?آجلة(?![\w])", text, re.IGNORECASE)
    return "BOTH" if spot and fut else "SPOT" if spot else "FUTURES" if fut else None


def stated_market(raw_text: Optional[str]) -> Optional[str]:
    statement = market_statement(raw_text)
    return statement if statement != "BOTH" else None


def reading_market(reading: Any) -> Optional[str]:
    """The market exactly as the AI reading carries it (SPOT/FUTURES), else
    None. No template fills an omission and no template overrides a value."""
    value = str((reading or {}).get("market") or "").strip().upper()
    return value if value in {"SPOT", "FUTURES"} else None


def market_conflict(reading: Any, raw_text: Optional[str]) -> bool:
    """Named-conflict evidence only: the text names two markets, or names one
    market that differs from the reading's. Never a reason to drop/replace."""
    declared = market_statement(raw_text)
    supplied = reading_market(reading)
    return declared == "BOTH" or bool(supplied and declared and supplied != declared)


def _plain(value: Any) -> Optional[str]:
    d = _dec(value)
    return None if d is None or not d.is_finite() else format(d.normalize() if d == d.to_integral() else d, "f")


# Blockers that only mean "this reading is not fully matched to the text": the reading is complete and well formed, so
# it is simulated provisionally and labelled (owner 50542858). Everything else (missing field, geometry, changed text,
# no AI reading) still blocks.
PROVISIONAL_OK = frozenset({"UNREAD", "NOT_IN_TEXT", "GATE_REMOVED", "UNRESOLVED", "NO_CONTRACT", "AI_LOCAL_CONFLICT"})


_PRICE_FIELDS = frozenset({"entry", "entry_high", "entry_levels", "stop_loss", "targets", "reading"})


def _provisional_ok(code: str, field: str) -> bool:
    """Only an unmatched PRICE may be simulated provisionally. An asset or side the text does not carry never is."""
    if code not in PROVISIONAL_OK:
        return False
    if code in ("NOT_IN_TEXT", "GATE_REMOVED"):
        return str(field).split("[")[0] in _PRICE_FIELDS
    return True


def _verified_stop_close(reading: dict, raw_text: Optional[str]) -> dict:
    """The close-conditioned stop timeframe, only when the post states it AND the model read it (re-checked here):
    a close word and that timeframe, or a stop stated on a frame (register D16). Owner 63130801: the system never
    guesses or injects a stop the model did not read; a frame-stated stop the reading missed stays unread and is
    flagged for review (see blockers: UNREAD stop_close_frame)."""
    from capitalguard.application.services.stop_close_evidence import normalize_stop_close, stop_close_in_text
    tf = normalize_stop_close((reading or {}).get("stop_close"))
    if tf:   # owner 63130801: the model read it; the system does not second-guess it against the text
        return {"stop_close": tf}
    return {}


def _market_note(record: Any) -> Optional[str]:
    from capitalguard.application.services.market_entry import card_note
    return card_note(record.get("market_entry")) if isinstance(record, dict) else None


def adapt(record: Any, raw_text: Optional[str], leverage: Optional[str] = None, allow_provisional: bool = True) -> Optional[dict]:
    """The single-truth-shaped record for a qualifying AI_FIRST record, else None. A complete reading that is only
    unmatched to the text comes back marked provisional (needs_review, with named reasons)."""
    from capitalguard.application.services.historical_single_truth import RECORD_MODE

    found = blockers(record, raw_text)
    provisional = False
    if found:
        if not allow_provisional or any(not _provisional_ok(code, field) for code, field in found):
            return None
        provisional = True
    reading = record["final_reading"]
    from capitalguard.application.services.historical_structured_review import source_review as _sr
    review = _sr(record, raw_text or "")
    _entry_levels = review["entry_levels"] or review.get("entry_levels_all") or []
    # Shares travel only as the AI reading carries them (observed/corrected,
    # bound to their target by the evidence gate); a share stated in the raw
    # text but absent from the reading stays None and is flagged money-only.
    stated_shares = [row["share_pct"] for row in review["data_contract"]["shares"]["targets"]]
    extra_reasons = [REASON_AR[code] for code, _f in review.get("money_issues") or [] if code in REASON_AR]
    if market_conflict(reading, raw_text):
        # Template evidence names the conflict only: the reading's market
        # stays the record (never dropped or replaced), labelled for review.
        if ("MARKET_CONFLICT", "market") not in (review.get("issues") or []):
            review.setdefault("issues", []).append(("MARKET_CONFLICT", "market"))
        extra_reasons.append("السوق المقروء لا يطابق التصريح الواضح في النص أو أن النص يذكر سوقين (السوق)")
    if extra_reasons:
        provisional = True
    prices = [_plain(t.get("price")) for t in reading["targets"] if isinstance(t, dict)]
    side_field = ((record.get("contract") or {}).get("fields") or {}).get("side") or {}
    side_stated = bool((side_field.get("source") or {}).get("span"))  # a written word; a geometry-proven side is PRICE_ORDER
    return {
        "mode": RECORD_MODE,
        "adapted_from": ADAPTED_FROM,
        # internal statistics only; never shown on a card (owner 50586535/50588191: no "assumed/inferred" label)
        "side_source": "STATED" if side_stated else "PRICE_ORDER",
        "needs_review": provisional,
        "provisional": provisional,
        "reasons": (review_reason_lines(record, raw_text) + extra_reasons) if provisional else [],
        "entry_note": "\n".join(x for x in [_market_note(record), *unused_number_lines(record)] if x) or None,
        "assumptions": [],  # equal split is a separate scenario, never an applied default
        "structured_review": review,
        "reading": {
            "asset": str(reading["asset"]).upper(),
            "side": str(reading["side"]).upper(),
            "entry": _plain(reading["entry"]),
            "stop_loss": _plain(reading["stop_loss"]),
            "targets": prices,
            "target_levels": [{"price": p, "price_to": None, "pct": (stated_shares[i] if i < len(stated_shares) else None),
                               "share_source": review["data_contract"]["shares"]["targets"][i]["share_source"]}
                              for i, p in enumerate(prices)],
            "market": reading_market(reading),
            "entry_high": _plain(reading.get("entry_high")) if reading.get("entry_high") not in (None, "") else None,
            **({"entry_levels": _entry_levels} if _entry_levels else {}),
            **({"entry_weights_conflicting": True} if review.get("entry_weights_conflicting") else {}),
            # The AI reading is the record: its leverage travels unless a caller
            # explicitly supplied one. Dropping it here (the production caller
            # never passed it) lost leverage=>Futures market inference for every
            # non-authoritative receipt (ENA receipt 691).
            "leverage": leverage if leverage is not None else reading.get("leverage"),
            **_verified_stop_close(reading, raw_text),
        },
    }



def authoritative_receipt(receipt) -> bool:
    meta = getattr(receipt, "metadata_json", None) or {}
    return (meta.get("intake_mode") == "DIRECT_AUTO" and not meta.get("media")
            and getattr(receipt, "source_origin_type", None) == "CHANNEL"
            and getattr(receipt, "source_chat_id", None) is not None
            and getattr(receipt, "source_message_id", None) is not None)


def authoritative_record(record: dict, raw_text: str) -> Optional[dict]:
    """Validate one reading, never replace it with candidates from the source text."""
    from capitalguard.application.services.financial_consistency_service import FinancialConsistencyService
    from capitalguard.application.services.historical_ai_routing_record import raw_text_sha256
    from capitalguard.application.services.historical_single_truth import RECORD_MODE
    from capitalguard.application.services.historical_structured_review import source_review

    original = record.get("final_reading") or {}
    if not original:
        return None
    text = effective_text(record, raw_text) or ""
    fallback = record.get("mode") == "LOCAL_FALLBACK"  # frozen 2026-12-22 19:52: provenance tag only, never a decision
    targets = [t for t in (original.get("targets") or []) if isinstance(t, dict)]
    structure = source_review(record, text)
    issues = list(structure["issues"])
    if fallback:
        # AI alone reads; a legacy local reading waits for AI or documented human correction.
        issues.append(("AI_READING_UNAVAILABLE", "reading"))
    if record.get("raw_text_sha256") != raw_text_sha256(text):
        issues.append(("SOURCE_CHANGED", "text"))
    # The AI reading's market is the record. The market-word template is
    # evidence only: it names MARKET_CONFLICT when the text names two
    # markets or a different one, and source_review above names the
    # MARKET_NOT_CARRIED hold when the text states a market the reading
    # did not carry -- but it never drops, replaces, or fills the value,
    # and a market absent from the reading stays absent (None).
    if market_conflict(original, text):
        issues.append(("MARKET_CONFLICT", "market"))
    market = reading_market(original)
    check = FinancialConsistencyService().check(side=original.get("side"), entry=original.get("entry"),
                                                  stop_loss=original.get("stop_loss"), targets=targets)
    errors = {"LONG_STOP_MUST_BE_BELOW_ENTRY": "stop_loss", "SHORT_STOP_MUST_BE_ABOVE_ENTRY": "stop_loss",
              "LONG_TARGET_MUST_BE_ABOVE_ENTRY": "targets", "SHORT_TARGET_MUST_BE_BELOW_ENTRY": "targets",
              "LONG_TARGETS_NOT_ASCENDING": "targets", "SHORT_TARGETS_NOT_DESCENDING": "targets",
              "TARGET_CLOSE_PERCENT_INVALID": "targets", "TARGET_CLOSE_PERCENT_OVER_100": "targets"}
    money_codes = {"TARGET_CLOSE_PERCENT_INVALID", "TARGET_CLOSE_PERCENT_OVER_100"}
    issues.extend((code, errors[code]) for code in check.errors if code in errors and code not in money_codes)
    if any(code in money_codes for code in check.errors) and not any(c == "SHARES_NOT_CARRIED" for c, _ in issues):
        issues.append(("SHARES_NOT_CARRIED", "targets"))
    structure["issues"] = list(dict.fromkeys(issues))
    from capitalguard.application.services.historical_structured_review import MONEY_ONLY_CODES
    path_issues = [i for i in structure["issues"] if i[0] not in MONEY_ONLY_CODES]
    money_issues = [i for i in structure["issues"] if i[0] in MONEY_ONLY_CODES]
    structure["path_issues"], structure["money_issues"] = path_issues, money_issues
    prices = [_plain(t["price"]) for t in targets if t.get("price") is not None]
    share_rows = structure["data_contract"]["shares"]["targets"]
    levels = [{"price": _plain(t["price"]), "price_to": None,
               "pct": share_rows[i]["share_pct"] if i < len(share_rows) else None,
               "share_source": share_rows[i]["share_source"] if i < len(share_rows) else "UNKNOWN"}
              for i, t in enumerate(targets) if t.get("price") is not None]
    entry_levels = structure.get("entry_levels") or structure.get("entry_levels_all") or []
    return {"mode": RECORD_MODE, "authoritative_projection": True,
            "reading_source": "local_fallback" if fallback else "ai",
            # Money-only issues run the path provisionally; only path issues review-block.
            "needs_review": bool(path_issues), "provisional": bool(money_issues) and not path_issues,
            "structured_review": structure,
            "reading": {"asset": original.get("asset"), "side": original.get("side"), "entry": _plain(original.get("entry")),
                        "stop_loss": _plain(original.get("stop_loss")), "targets": prices, "target_levels": levels,
                        "market": market, "entry_high": _plain(original.get("entry_high")),
                        **({"entry_levels": entry_levels} if entry_levels else {}),
                        **({"entry_weights_conflicting": True} if structure.get("entry_weights_conflicting") else {}),
                        "leverage": original.get("leverage"), "stop_close": original.get("stop_close")}}

def review_reason_lines(record: Any, raw_text: Optional[str] = None) -> list:
    """Arabic lines naming each blocker with its field, for the card of a record that cannot be replayed yet."""
    lines, seen = [], set()
    for code, field in blockers(record, raw_text):
        if code == "FAILURE":
            # The field here is the stored failure class itself: name its
            # Arabic meaning, never the class/code in parentheses.
            base = _FAILURE_AR.get(str(field), REASON_AR["FAILURE"])
            label = None
        else:
            base = REASON_AR.get(code) or REASON_AR.get(str(field)) or "سبب غير محدد في القراءة"
            # Only a field with a known Arabic name is named; any other field
            # value (a failure class, an outcome, an unresolved-reason code)
            # is internal vocabulary and stays off the card.
            label = _FIELD_AR.get(field.split("[")[0])
        line = f"{base} ({label})" if label else base
        if code == "UNREAD" and isinstance(record, dict) and record.get("unread_numbers"):
            _rest = [str(n) for n in record["unread_numbers"]]
            line = f"{base}: " + "، ".join(_rest[:6]) if _rest else base
        line = re.sub(r"\s*\((?:[A-Z][A-Z0-9_]{3,})\)\s*$", "", line)   # an internal code is never shown to the user
        if line not in seen:
            seen.add(line)
            lines.append(line)
    _local = REASON_AR["AI_LOCAL_CONFLICT"]
    if len(lines) > 1:   # the local parser is not a reader any more: its disagreement is shown only when it is the sole reason
        lines = [x for x in lines if not x.startswith(_local)]
    # The reason that names a left-out price always comes first, so a display cap never cuts it.
    lines.sort(key=lambda x: 0 if ": " in x and any(ch.isdigit() for ch in x) else 1)
    return lines


def unused_number_lines(record: Any) -> list:
    """Information only: numbers in the post that the model did not use as plan values (context, exit price, ids)."""
    if not isinstance(record, dict):
        return []
    rest = [str(n) for n in record.get("unread_numbers") or [] if not str(n).endswith(".")]
    return ["ℹ️ أرقام في النص لم يستخدمها النموذج كقيم للخطة: " + "، ".join(rest[:6])] if rest else []


def assumption_lines(record: Any) -> list:
    """Display-only assumptions of a consumed record."""
    if isinstance(record, dict) and ("TARGET_ALLOCATION_DEFAULT" in (record.get("assumptions") or []) or (record.get("mode") in CONSUMABLE_MODES and record.get("unresolved_reasons"))):
        return ["نسب الإغلاق عند كل هدف غير مذكورة في الرسالة؛ لا نتيجة رسمية، والتوزيع المتساوي سيناريو منفصل خارج المقام"]
    return []
