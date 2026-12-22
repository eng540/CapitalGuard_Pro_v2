"""The ONE correction consistency gate (plan stage 3).

Bot confirmed correction, Web Intake correction and the final defense
before materialization all call correction_blockers here — no parallel
weaker check anywhere. Local code only labels/blocks; it never fills a
value the AI reading or the documented human correction did not carry.
"""
from __future__ import annotations

import re
from decimal import Decimal
from typing import Any, Dict, List, Optional


def _is_spot(preview: Dict[str, Any]) -> bool:
    return str(preview.get("market") or "").strip().lower() == "spot"

def _has_leverage(preview: Dict[str, Any]) -> bool:
    lev = preview.get("leverage")
    return lev not in (None, "", 0)

def _is_forward(preview: Dict[str, Any]) -> bool:
    """A forwarded-text draft: it can only be FOLLOWED (a watch item). It never publishes."""
    return preview.get("source") == "forward"

def _written_target_shares(preview: Dict[str, Any], prices) -> Optional[List[Decimal]]:
    """Shares the raw text itself prints beside target prices, or None when it prints none.

    Only an unsigned N% after a target price on the same line (or an explicit
    "N% each / لكل هدف") counts as a written share; a signed gain (+5%) does not.
    A % sign on a target line with no readable number returns [] (written but
    unreadable) so it can never pass as absent. Absence is never inferred from
    pct_observed: the raw text is the evidence."""
    raw = str(preview.get("raw_text") or "")
    if not raw or not prices:
        return None
    each = re.search(r"(?<![\w.+\-])([0-9]+(?:\.[0-9]+)?)\s*[%٪]\s*(?:each|per\s+target|لكل\s+هدف|لكل)",
                     raw, re.IGNORECASE)
    if each:
        return [Decimal(each.group(1))] * len(prices)
    found: List[Optional[Decimal]] = []
    unreadable = False
    for price in prices:
        share = None
        for line in raw.splitlines():
            # The price as printed may carry thousands separators; match its plain form too.
            plain = format(price.normalize(), "f")
            hit = re.search(r"(?<![0-9.])" + re.escape(plain) + r"(?![0-9.])", line.replace(",", ""))
            if not hit:
                continue
            rest = line.replace(",", "")[hit.end():]
            m = (re.search(r"(?<![\w.+\-])([0-9]+(?:\.[0-9]+)?)\s*[%٪]", rest)
                 or re.search(r"@\s*([0-9]+(?:\.[0-9]+)?)(?![0-9.])", rest))
            if m:
                share = Decimal(m.group(1))
                break
            if re.search(r"[%٪]", rest) and re.search(r"(?i)\bTP\d*\b|هدف|target", line):
                unreadable = True
        found.append(share)
    if unreadable and all(v is None for v in found):
        return []
    if all(v is None for v in found):
        return None
    return found  # type: ignore[return-value]

def _level_blockers(preview: Dict[str, Any]) -> List[str]:
    """Validate populated levels once, for text save, card and approval alike.

    Structural rules (target order, stated shares) apply to an unedited paste
    exactly as to edited values; only a forwarded follow-only draft is exempt
    (its correction path re-checks with source cleared). MARKET uses a live
    entry at publish, so entry-relative checks stay off for it while the
    structural checks still run. Truly absent shares (every share 0/unstated
    and none written in the raw text) pass to review, where the final shares
    are announced; written-but-unread or invalid shares never pass as absent."""
    side = str(preview.get("side") or "").upper()
    if side not in ("LONG", "SHORT"):
        return []
    market = str(preview.get("order_type") or "").upper() == "MARKET"
    edited = bool(preview.get("values_edited"))
    structural = edited or not _is_forward(preview)
    targets = preview.get("targets") or []
    terms = [] if _is_forward(preview) else (preview.get("entry_terms") or [])
    try:
        prices = [Decimal(str(t["price"])) for t in targets]
        entries = [
            Decimal(str(term[k])) for term in terms
            for k in ("price", "price_to") if term.get(k) is not None
        ] or [
            Decimal(str(preview[k])) for k in (("entry",) if _is_forward(preview) else ("entry", "entry_high"))
            if preview.get(k) not in (None, "")
        ]
        stop = Decimal(str(preview["stop_loss"])) if preview.get("stop_loss") not in (None, "") else None
        if any(not p.is_finite() or p <= 0 for p in prices + entries + ([stop] if stop is not None else [])):
            return ["الأسعار يجب أن تكون أرقامًا موجبة ومحددة."] if edited else []
    except (KeyError, TypeError, ArithmeticError, ValueError):
        return ["الأسعار غير صالحة."] if edited else []
    if not edited and (not prices or not entries or stop is None) and not (market and prices):
        return []  # The existing read path reports missing fields separately.
    long = side == "LONG"
    if not market:
        # Entry-relative inconsistency is the more specific reason; structural
        # share/order rules still bind once levels agree with the entry.
        if stop is not None and any(stop >= entry if long else stop <= entry for entry in entries):
            return [f"مستويات غير متسقة: في {side} يجب أن يكون الوقف {'أقل' if long else 'أعلى'} من كل دخول"]
        if any(p <= entry if long else p >= entry for p in prices for entry in entries):
            return [f"مستويات غير متسقة: في {side} يجب أن تكون الأهداف {'أعلى' if long else 'أقل'} من كل دخول"]
    if structural and targets:
        shares: List[Optional[Decimal]] = []
        for t in targets:
            raw_share = t.get("close_percent") if isinstance(t, dict) else None
            if raw_share in (None, ""):
                shares.append(None)
                continue
            try:
                share = Decimal(str(raw_share))
            except (ArithmeticError, ValueError):
                return ["حصص الأهداف غير صالحة. صحّح حصة كل هدف TP ثم أكّد."]
            if not share.is_finite() or share < 0 or share > 100:
                return ["حصص الأهداف غير صالحة. صحّح حصة كل هدف TP ثم أكّد."]
            shares.append(share)
        stated = [v for v in shares if v]
        written = _written_target_shares(preview, prices)
        if not edited and written is not None and written != shares:
            return ["حصص الأهداف مكتوبة في النص ولم تُقرأ كما هي. صحّح حصص الأهداف TP ثم أكّد."]
        if not stated and any(isinstance(t, dict) and t.get("pct_observed") is True for t in targets):
            return ["حصص الأهداف مكتوبة في النص ولم تُقرأ كما هي. صحّح حصص الأهداف TP ثم أكّد."]
        if (not stated and written is not None
                and any(v is not None and v == 0 for v in written)):
            # Written [0, 0] (or "0% each") is a stated invalid share, never
            # absent shares: it stops here with its own named reason. Truly
            # absent shares (nothing written) still pass to review below.
            return ["حصص الأهداف المكتوبة غير صالحة: حصة كل هدف TP يجب أن تكون أكبر من صفر "
                    "ومجموعها 100%. صحّح الحصص ثم أكّد."]
        if stated and (len(stated) != len(shares) or sum(stated, Decimal(0)) != 100):
            return ["مجموع حصص الأهداف يجب أن يكون 100%."]
        if any(a >= b if long else a <= b for a, b in zip(prices, prices[1:])):
            return ["رتّب الأهداف حسب الاتجاه، بدءًا بالأقرب للدخول."]
        if len(terms) == 2 and not any(t.get("price_to") for t in terms) and any(
                a <= b if long else a >= b for a, b in zip(entries, entries[1:])):
            return ["رتّب الدخول الأول ثم الثاني حسب الاتجاه."]
    return []

def _positive_decimal(value):
    try:
        number = Decimal(str(value))
    except (ArithmeticError, TypeError, ValueError):
        return None
    return number if number.is_finite() and number > 0 else None

def _correction_structure_blocker(preview: Dict[str, Any]):
    """Full structure gate: every share positive, a resolved second entry kept with its share,
    an unresolved two-price entry refused instead of silently sending one price."""
    if _positive_decimal(preview.get("entry")) is None or _positive_decimal(preview.get("stop_loss")) is None:
        return "سعر الدخول Entry أو وقف الخسارة Stop Loss غير صالح. صحّحهما ثم أكّد."
    targets = preview.get("targets") or []
    shares = []
    for target in targets:
        if not isinstance(target, dict) or _positive_decimal(target.get("price")) is None:
            return "أحد أسعار الأهداف Targets غير صالح. صحّحه ثم أكّد."
        share = _positive_decimal(target.get("close_percent"))
        if share is None or share > 100:
            return "حصة كل هدف TP يجب أن تكون أكبر من صفر ولا تتجاوز 100%. صحّح الحصص ثم أكّد."
        shares.append(share)
    if sum(shares, Decimal(0)) != 100:
        return "مجموع حصص الأهداف يجب أن يكون 100%."
    _prices = [_positive_decimal(t.get("price")) for t in targets]
    if len(_prices) != len(set(_prices)):
        return "أسعار الأهداف مكررة. احذف التكرار ثم أكّد."
    terms = preview.get("entry_terms") or []
    kind = str(preview.get("entry_kind") or "").upper()
    if preview.get("entry_unread") or preview.get("entry_high") is not None or kind == "ZONE" \
            or any(isinstance(t, dict) and t.get("price_to") is not None for t in terms):
        return ("الدخول Entry غير محسوم بسعرين (نطاق Zone). حدّد سعر دخول واحداً أو دخولين "
                "موزّعين Weighted بحصص، ثم أكّد.")
    if kind == "LADDER" and len(terms) != 2:
        return "الدخول الموزّع Weighted غير مكتمل: يلزم سعران بحصتين مجموعهما 100%."
    if len(terms) > 2:
        return "الدخول Entry بأكثر من سعرين غير مدعوم في المحاكاة. حدّد سعراً واحداً أو دخولين موزّعين."
    if len(terms) == 2:
        weights = []
        for term in terms:
            if not isinstance(term, dict) or _positive_decimal(term.get("price")) is None:
                return "أحد سعري الدخول الموزّع Weighted غير صالح. صحّحه ثم أكّد."
            weight = _positive_decimal(term.get("weight"))
            if weight is None or weight > 100:
                return "حصة كل دخول موزّع Weighted يجب أن تكون أكبر من صفر ولا تتجاوز 100%."
            weights.append(weight)
        if sum(weights, Decimal(0)) != 100:
            return "مجموع حصص الدخول الموزّع Weighted يجب أن يكون 100%."
        if _positive_decimal(terms[0].get("price")) != _positive_decimal(preview.get("entry")):
            return "قيم الدخول Entry غير متسقة بين السعر الأول والدخول الموزّع Weighted. صحّحها ثم أكّد."
    elif len(terms) == 1:
        term = terms[0]
        if not isinstance(term, dict) or _positive_decimal(term.get("price")) is None:
            return "سعر الدخول Entry غير صالح. صحّحه ثم أكّد."
        weight = term.get("weight")
        if weight is not None and _positive_decimal(weight) != 100:
            return "حصة الدخول الواحد Entry يجب أن تكون 100% أو دخولين موزّعين Weighted بحصص."
    return None

def correction_blockers(preview: Dict[str, Any]) -> List[str]:
    """One Arabic reason a corrected reading cannot enter historical simulation yet."""
    missing = [lbl for key, lbl in (("asset", "الأصل"), ("side", "الاتجاه"), ("entry", "الدخول"),
                                    ("stop_loss", "الوقف"), ("targets", "الأهداف"))
               if preview.get(key) in (None, "", [])]
    if missing:
        return ["حقول ناقصة: " + "، ".join(missing) + ". أكملها ثم أكّد."]
    if str(preview.get("side") or "").upper() not in {"LONG", "SHORT"}:
        return ["الاتجاه غير محدد. اختر شراء LONG أو بيع SHORT ثم أكّد."]
    if str(preview.get("market") or "").strip().upper() not in {"FUTURES", "SPOT"}:
        return ["السوق غير محدد. اختر فوري Spot أو العقود الآجلة Futures ثم أكّد."]
    if _is_spot(preview) and str(preview.get("side")).upper() == "SHORT":
        return ["فوري Spot يدعم شراء LONG فقط. عدّل الاتجاه أو السوق ثم أكّد."]
    if _is_spot(preview) and _has_leverage(preview):
        return ["الرافعة Leverage للعقود الآجلة Futures فقط. احذفها أو غيّر السوق ثم أكّد."]
    structural = _correction_structure_blocker(preview)
    if structural:
        return [structural]
    # source=None so weighted entry terms are level-checked too (the forward path skips them).
    levels = _level_blockers(dict(preview, source=None, values_edited=True, order_type="LIMIT"))
    if levels:
        return levels[:1]
    if not (preview.get("channel_info") or {}).get("id") or not preview.get("message_date"):
        return ["سياق المصدر غير مكتمل: قناة المصدر أو وقت النشر الأصلي غير مثبت، فلا محاكاة تاريخية."]
    return []


def contradiction_blockers(preview: Dict[str, Any]) -> List[str]:
    """Contradictions that must never persist even in an incomplete
    correction: Spot with SHORT, Spot with remaining leverage, duplicate
    target prices, a zero/negative stated share, wrong-side levels.
    Missing fields are not contradictions — an incomplete correction may
    be saved for review, it just cannot be accepted/simulated."""
    out: List[str] = []
    if _is_spot(preview) and str(preview.get("side") or "").upper() == "SHORT":
        out.append("فوري Spot يدعم شراء LONG فقط. عدّل الاتجاه أو السوق ثم أكّد.")
    if _is_spot(preview) and _has_leverage(preview):
        out.append("الرافعة Leverage للعقود الآجلة Futures فقط. احذفها أو غيّر السوق ثم أكّد.")
    prices = []
    rows = list(preview.get("targets") or [])
    shares = [t.get("close_percent", t.get("percentage")) if isinstance(t, dict) else None
              for t in rows]
    any_stated = any((_positive_decimal(v) or 0) > 0 for v in shares if v not in (None, ""))
    for t, share in zip(rows, shares):
        price = _positive_decimal(t.get("price") if isinstance(t, dict) else t)
        if price is not None:
            prices.append(price)
        if share not in (None, ""):
            value = _positive_decimal(share)
            # Zero beside no stated split is the unstated default, not a
            # contradiction; zero beside stated shares (or observed) is.
            observed = isinstance(t, dict) and t.get("pct_observed") is True
            if (value is not None and value > 100) or (
                    value is None and (observed or any_stated)):
                out.append("حصة كل هدف TP يجب أن تكون أكبر من صفر ولا تتجاوز 100%. صحّح الحصص ثم أكّد.")
                break
    if len(prices) != len(set(prices)):
        out.append("أسعار الأهداف مكررة. احذف التكرار ثم أكّد.")
    return out



def with_implicit_single_share(preview: Dict[str, Any]) -> Dict[str, Any]:
    """A single target with no stated share closes the whole position: the
    implicit 100% is the plan's own meaning, not an invented split. Applied
    only when building a correction preview from a stored reading whose
    share default is 0/None; multi-target splits are never touched."""
    targets = preview.get("targets") or []
    if len(targets) == 1 and isinstance(targets[0], dict):
        share = targets[0].get("close_percent", targets[0].get("percentage"))
        if share in (None, "", 0, "0", 0.0):
            preview = {**preview, "targets": [{**targets[0], "close_percent": 100}]}
    return preview
