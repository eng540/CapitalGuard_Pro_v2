"""Single source of truth for signal reading (owner directive 2026-11-30): the AI reading is the only record.

Operators around the model (no local-parser value ever enters the result, no financial decision is taken here):
  * `parse_reading`     - shape only; raises ValueError for anything that is not the schema;
  * `verify`            - format, evidence-in-text, evidence-bound-to-role, arithmetic, geometry. It never corrects a value;
  * `read_single_truth` - the re-ask loop: a failed check goes back to the model as a neutral machine-built note, max N times.
"""
from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, Awaitable, Callable, Optional

READ, NEEDS_REVIEW, PENDING, NOT_SIGNAL = "READ", "NEEDS_REVIEW", "PENDING", "NOT_SIGNAL"
SIDE_STATED, SIDE_INFERRED, SIDE_NONE = "STATED", "INFERRED_FROM_PRICES", "NONE"
KINDS = {"SIGNAL", "ANALYSIS", "UPDATE", "CLOSED_REPORT", "TEST", "SHOWCASE", "TARGET_HIT"}
_KIND_ALIASES = {"RESULT": "CLOSED_REPORT", "NOT_SIGNAL": "ANALYSIS"}  # legacy reader words, normalized to the unified types
CLAIM_KINDS = {"NONE", "TARGET_HIT", "PROFIT_CLAIM", "CLOSED_RESULT", "PARTIAL_PROFIT"}
MAX_EVIDENCE = 80
# Above this no Binance USDⓈ-M perpetual can state a leverage (as of 2025-08-19 BTCUSDT/ETHUSDT tier-1 max is 150x,
# https://www.binance.com/en/futures/trading-parameters/perpetual/leverage-margin). Review flag only, never a clamp:
# the leverage is confirmed against the message, never treated as wrong.
MAX_STATED_LEVERAGE = 150

_DIGITS = {ord(c): str(i) for i, c in enumerate("٠١٢٣٤٥٦٧٨٩")}
_DIGITS.update({ord(c): str(i) for i, c in enumerate("۰۱۲۳۴۵۶۷۸۹")})
_DIGITS.update({ord("٫"): ".", ord("٬"): ",", ord("٪"): "%", ord("×"): "x", 0xA0: " ", 0x200B: "", 0x200E: "", 0x200F: ""})
_NUM = re.compile(r"(?<![\w.,])([0-9][0-9,]*(?:\.[0-9]+)?)([kmb]?)x?(?![\w])")
_LABEL = re.compile(r"(?<!\w)(?:entry|entries|tp|target|targets|sl|e|t|دخول|هدف)\s*#?\s*\d{1,2}(?!\d|[.,]\d)\s*[)\]:.\-–—=➜→>]*", re.I)
_PCT = re.compile(r"\(?\s*\d+(?:\.\d+)?\s*%\s*\)?")
_PCT_FIG = re.compile(r"(\d+(?:[.,]\d+)?)\s*%")
# The position-share figure in an evidence phrase: the one after the package sign, or the one the word "each" refers to.
_SHARE_PCT = re.compile(r"\U0001F4E6\s*(\d+(?:[.,]\d+)?)\s*%|(\d+(?:[.,]\d+)?)\s*%\s*each")
# Gain multiples: suffix "2x"/"2×" (× is folded to x by _norm) and prefix "x2" spellings.
_MULT_SFX = re.compile(r"(?<![\w.,])([0-9][0-9,]*(?:\.[0-9]+)?)([km]?)x(?!\w)")
_MULT_PFX = re.compile(r"(?<![\w.,])x([0-9][0-9,]*(?:\.[0-9]+)?)(?![\w.,])")
_ENTRY_WORD = re.compile(r"\bentr(?:y|ies|ance)\b|\benter\b|(?<!\w)دخول(?!\w)")
_ENTRY_LINE = re.compile(r"^\W{0,3}(?:entr(?:y|ies|ance|ing)?\b|enter\b|دخول(?!\w))[^0-9=]*$")
_ENTRY_HEADER = re.compile(r"^\W{0,3}(?:entr(?:y|ies|ance|ing)?\b|enter\b|دخول(?!\w))\s*[:：\-–—]?\s*$")
_UNPRICED_MARK = re.compile(r"\bright here\b|\bcmp\b|\bat market\b")


def _share_pct(ev: str) -> Optional[Decimal]:
    m = _SHARE_PCT.search(ev)
    if not m:
        return None
    return _to_decimal(next(g for g in m.groups() if g is not None))
_LONG = ("long", "buy", "لونج", "شراء")
_SHORT = ("short", "sell", "شورت", "بيع")
# Same breadth rule as historical_ai_first_adapter.market_statement
# (2026-12-30): singular "future" and the verb/idiom "spot" ("spot the
# breakout", "on the spot") name no market, so they cannot evidence one
# either; "the spot market" and an explicit label value "Market: Future" do.
_MARKET = re.compile(
    r"\bspot\s+market\b"
    r"|(?<!on the )\bspot\b(?!\s+(?:the|a|an|this|that|these|those|it|them)\b)"
    r"|\bfutures\b|\bfuture\s+contracts?\b"
    r"|\bmarket\s*[:：\-–—=]\s*future\b(?![^\S\r\n]+(?:updates?|outlook|forecast|plans?|price|targets?)\b)"
    r"|\bperp\w*\b|سبوت|فيوتشر", re.I)
_PLAN_WORDS = re.compile(r"\b(entry|stop ?loss|invalidation|tp ?\d?|targets?|leverage|lev)\b", re.I)


class AiProviderError(Exception):
    """The provider could not answer (transport, deadline, quota). Maps to PENDING, never to a guess.
    transient=True means a retry may succeed (transport, timeout, 429, 5xx); permanent answers
    (reader disabled, 400/401/403/404, misconfiguration) are not retried."""

    def __init__(self, message: str = "", transient: bool = True):
        super().__init__(message)
        self.transient = transient


@dataclass(frozen=True)
class Failure:
    code: str
    field: str
    detail: str
    blocking: bool = True

    def question(self) -> str:
        # Neutral re-ask feedback: field and check only, never a desired
        # value, sum, or price the model could copy instead of re-reading.
        detail = re.sub(r"[0-9][0-9,.]*%?", "<value>", self.detail)
        return f"[{self.code}] {self.field}: {detail}"


@dataclass
class Reading:
    kind: str
    asset: Optional[str] = None
    asset_evidence: str = ""
    side: Optional[str] = None
    side_source: str = SIDE_NONE
    side_evidence: str = ""
    entries: list = field(default_factory=list)      # [{"price","price_to","pct","evidence"}]
    stop_loss: Optional[Decimal] = None
    stop_evidence: str = ""
    targets: list = field(default_factory=list)
    market: Optional[str] = None
    market_evidence: str = ""
    order_type: Optional[str] = None  # LIMIT | MARKET | STOP_MARKET | BREAKOUT, only as the AI read it
    order_type_evidence: str = ""
    leverage: Optional[int] = None
    leverage_raw: Optional[str] = None  # as written ("20x", "3/5x"); a range is never reduced to one end
    leverage_evidence: str = ""
    claim_kind: Optional[str] = None
    signal_count: int = 1
    entry_kind: Optional[str] = None
    stop_close: Optional[str] = None   # timeframe whose CLOSE triggers the stop ("1d","4h","1h","15m"); None = plain touch
    # Entry weights still conflict after the re-asks (sum != 100, or a weight
    # not bound to its evidence): money-only. The proven prices still run the
    # simulation/activations; official PnL/R are blocked downstream and the
    # result stays outside the denominator (entry_weights_conflicting flag).
    entry_weights_conflicting: bool = False
    raw: dict = field(default_factory=dict)

    @property
    def activatable_side(self) -> bool:
        """An inferred side is shown as inferred and is not activatable until the owner decides otherwise."""
        return self.side is not None and self.side_source == SIDE_STATED


@dataclass
class Outcome:
    status: str
    reading: Optional[Reading]
    failures: list
    attempts: int
    error: Optional[str] = None  # the provider error class behind a PENDING (e.g. "reader_disabled")


# ---------------------------------------------------------------- numbers
def _norm(text: Any) -> str:
    return re.sub(r"\s+", " ", str(text or "").translate(_DIGITS)).strip().lower()


def _norm_lines(text: Any) -> str:
    # _norm with line breaks kept: the market check's same-line exclusion
    # after a "Market: Future" label must not see the next line's first
    # word (Target/Price/Update) as if it followed on the same line.
    return re.sub(r"[^\S\r\n]+", " ",
                  str(text or "").translate(_DIGITS)).strip().lower()


def _to_decimal(token: str) -> Optional[Decimal]:
    """'0,5000' is 0.5; '1,234' and '64,500.5' are thousands; '5,5' is 5.5. Never raises."""
    try:
        if "," in token and "." not in token:
            head, _, tail = token.partition(",")
            if re.fullmatch(r"[1-9]\d{0,2}(,\d{3})+", token):
                token = token.replace(",", "")
            elif token.count(",") == 1 and head:
                token = head + "." + tail
            else:
                return None
        elif "," in token:
            if not re.fullmatch(r"[1-9]\d{0,2}(,\d{3})+\.\d+", token):
                return None
            token = token.replace(",", "")
        d = Decimal(token)
        return d if d.is_finite() else None
    except (InvalidOperation, ValueError, ArithmeticError):
        return None


def _candidates(evidence: str) -> list:
    """Numbers of an evidence phrase after labels ('Entry 1 -', 'TP1)') and percentages are removed."""
    s = _PCT.sub(" ", _LABEL.sub(" ", _norm(evidence)))
    out = []
    for m in _NUM.finditer(s):
        d = _to_decimal(m.group(1))
        if d is None:
            continue
        out.append(d * {"k": 1000, "m": 1000000, "b": 1000000000}.get(m.group(2), 1))
    return out


def _dec(value: Any) -> Optional[Decimal]:
    if value is None or value == "" or isinstance(value, bool):
        if isinstance(value, bool):
            raise ValueError("price must be a number")
        return None
    try:
        d = Decimal(str(value).translate(_DIGITS).replace(",", ""))
    except (InvalidOperation, ValueError, ArithmeticError):
        raise ValueError("not a number")
    if not d.is_finite() or d <= 0:
        raise ValueError("price must be a positive finite number")
    return d


# ---------------------------------------------------------------- shape
def _obj(reply: dict, key: str) -> dict:
    v = reply.get(key)
    if v is None:
        return {}
    if not isinstance(v, dict):
        raise ValueError(f"{key} must be an object")
    return v


def _levels(rows: Any, name: str) -> list:
    if rows is None:
        return []
    if not isinstance(rows, list):
        raise ValueError(f"{name} must be a list")
    out = []
    for i, r in enumerate(rows, 1):
        if not isinstance(r, dict):
            raise ValueError(f"{name}[{i}] must be an object")
        pct = r.get("pct")
        if pct in (None, ""):
            p = None
        else:
            try:
                p = Decimal(str(pct))
            except (InvalidOperation, ValueError, ArithmeticError):
                raise ValueError(f"{name}[{i}].pct is not a number")
            if not p.is_finite() or p <= 0 or p > 100:
                raise ValueError(f"{name}[{i}].pct must be in (0, 100]")
        out.append({"price": _dec(r.get("price")), "price_to": _dec(r.get("price_to")), "pct": p,
                    "evidence": str(r.get("evidence") or "")})
    return out


def parse_reading(reply: Any) -> Reading:
    try:
        return _parse_reading(reply)
    except (ValueError, TypeError, InvalidOperation, ArithmeticError, AttributeError) as exc:
        raise ValueError(str(exc)[:160] or "unreadable reply")


def _parse_reading(reply: Any) -> Reading:
    if not isinstance(reply, dict):
        raise ValueError("reply is not an object")
    kind = str(reply.get("message_kind") or "").upper()
    kind = _KIND_ALIASES.get(kind, kind)
    if kind not in KINDS:
        raise ValueError("message_kind must be one of SIGNAL, ANALYSIS, UPDATE, CLOSED_REPORT, TEST, SHOWCASE, TARGET_HIT")
    claim_kind = str(reply.get("claim_kind") or "").strip().upper() or None
    if claim_kind is not None and claim_kind not in CLAIM_KINDS:
        raise ValueError("claim_kind is not a known claim type")
    try:
        signal_count = int(reply.get("signal_count") or 1)
    except (TypeError, ValueError):
        raise ValueError("signal_count must be a number")
    side, asset, market, stop, lev = (_obj(reply, k) for k in ("side", "asset", "market", "stop_loss", "leverage"))
    side_value = str(side.get("value") or "").upper() or None
    if side_value not in (None, "LONG", "SHORT"):
        raise ValueError("side.value must be LONG, SHORT or null")
    source = str(side.get("source") or (SIDE_STATED if side_value else SIDE_NONE)).upper()
    if source not in (SIDE_STATED, SIDE_INFERRED, SIDE_NONE):
        raise ValueError("side.source must be STATED, INFERRED_FROM_PRICES or NONE")
    market_value = str(market.get("value") or "").upper() or None
    if market_value not in (None, "SPOT", "FUTURES"):
        raise ValueError("market.value must be SPOT, FUTURES or null")
    # order_type is the AI reading's own field (owner correction 2026-12-27):
    # {value, evidence} like market, a bare string tolerated in form only.
    _order_raw = reply.get("order_type")
    if isinstance(_order_raw, dict):
        order_value, order_evidence = _order_raw.get("value"), str(_order_raw.get("evidence") or "")
    elif _order_raw in (None, ""):
        order_value, order_evidence = None, ""
    elif isinstance(_order_raw, str):
        order_value, order_evidence = _order_raw, ""
    else:
        raise ValueError("order_type must be an object, a string or null")
    order_value = re.sub(r"[ _-]+", "_", str(order_value or "").strip().upper()) or None
    if order_value not in (None, "LIMIT", "MARKET", "STOP_MARKET", "BREAKOUT"):
        raise ValueError("order_type.value must be LIMIT, MARKET, STOP_MARKET, BREAKOUT or null")
    entry_kind = str(reply.get("entry_kind") or "").upper() or None
    if entry_kind not in (None, "LADDER", "ZONE", "SINGLE"):
        raise ValueError("entry_kind must be LADDER, ZONE, SINGLE or null")
    lv = lev.get("value")
    leverage_raw = str(lv).strip() if isinstance(lv, str) and lv.strip() else None
    if leverage_raw is not None:
        m = re.fullmatch(r"([0-9]{1,3})\s*[xX×]?", leverage_raw)
        lv = int(m.group(1)) if m else None  # "3/5x" stays raw only; no end is chosen
    if lv is not None and (isinstance(lv, bool) or not isinstance(lv, (int, float)) or lv != lv or not 1 <= lv <= 1000):
        raise ValueError("leverage.value must be a number from 1 to 1000 or null")
    sc = reply.get("stop_close")
    from capitalguard.application.services.stop_close_evidence import normalize_stop_close, stop_close_seconds
    sc_raw = (sc.get("value") if isinstance(sc, dict) else sc)
    sc_value = normalize_stop_close(sc_raw)  # H1/H4/D1 and 1h/4h/1d alike
    if sc_raw not in (None, "") and (sc_value is None or stop_close_seconds(sc_value) is None):
        sc_value = "UNRESOLVED"  # stated but unresolvable: named, never dropped to a touch stop
    return Reading(
        kind=kind, asset=(str(asset.get("value") or "").upper() or None), asset_evidence=str(asset.get("evidence") or ""),
        side=side_value, side_source=source, side_evidence=str(side.get("evidence") or ""),
        entries=_levels(reply.get("entries"), "entries"), stop_loss=_dec(stop.get("value")),
        stop_evidence=str(stop.get("evidence") or ""), targets=_levels(reply.get("targets"), "targets"),
        market=market_value, market_evidence=str(market.get("evidence") or ""),
        order_type=order_value, order_type_evidence=order_evidence, entry_kind=entry_kind, stop_close=sc_value,
        leverage=int(lv) if lv is not None else None, leverage_raw=leverage_raw,
        leverage_evidence=str(lev.get("evidence") or ""), claim_kind=claim_kind,
        signal_count=signal_count, raw=reply)


# ---------------------------------------------------------------- verification
def _word_in(words: tuple, s: str) -> bool:
    return any(re.search(r"(?<!\w)" + re.escape(w) + r"(?!\w)", s) for w in words)


_CLOSE_WORDS = ("close", "closing", "closes", "closed", "إغلاق", "اغلاق", "إقفال", "اقفال", "يغلق", "إغلاقها")
_TF_TOKENS = {
    "1d": ("daily", "1d", "d1", "1 day", "يومي", "اليومي"),
    "4h": ("4h", "h4", "4 hour", "4-hour", "4 ساعات", "4 ساعة"),
    "1h": ("1h", "h1", "hourly", "1 hour", "1-hour", "ساعة", "ساعي"),
    "15m": ("15m", "m15", "15 min", "15-min", "15 دقيقة"),
}


def _close_phrase_matches(evidence_n: str, value: str) -> bool:
    """The evidence phrase itself must say CLOSE and name the same timeframe as the returned value."""
    latin = re.search(r"(?<![a-z])(?:close|closes|closed|closing)(?![a-z])", evidence_n)
    arabic = any(root in evidence_n for root in ("غلاق", "قفال", "يغلق", "تغلق"))   # Arabic takes prefixes (بإغلاق, والإغلاق)
    if not (latin or arabic):
        return False
    tokens = list(_TF_TOKENS.get(value, ()))
    if re.fullmatch(r"\d+[mhd]", value or ""):
        n, u = value[:-1], value[-1]
        tokens += [n + u, u + n] + ([f"{n} hour", f"{n}-hour", f"{n} ساعة", f"{n} ساعات"] if u == "h" else [f"{n} min", f"{n} دقيقة"] if u == "m" else [f"{n} day"])
    # whole-token match only: "14h" is not 4h, "11d" is not 1d, "اليوم" (today) is not a timeframe
    return any(re.search(r"(?<!\w)" + re.escape(tok) + r"(?!\w)", evidence_n) for tok in tokens)


def _evidence_in_text(text_n: str, evidence: str) -> bool:
    ev = _norm(evidence)
    return bool(ev) and ev in text_n


# Order-type mentions, longest named phrase first. A compound name consumes
# its words: the MARKET inside STOP MARKET (or TAKE PROFIT MARKET) names
# that compound, never a plain MARKET, and the LIMIT inside STOP LIMIT
# names no supported type at all. Unsupported compounds are listed so
# their words cannot be borrowed as evidence for a supported type.
_ORDER_MENTIONS = tuple(
    (name, re.compile(r"(?<!\w)(?:" + pattern + r")(?!\w)"))
    for name, pattern in (
        ("TRAILING_STOP_MARKET", r"trailing[ _-]?stop[ _-]?market"),
        ("TRAILING_STOP_LIMIT", r"trailing[ _-]?stop[ _-]?limit"),
        ("TAKE_PROFIT_MARKET", r"take[ _-]?profit[ _-]?market"),
        ("TAKE_PROFIT_LIMIT", r"take[ _-]?profit[ _-]?limit"),
        ("STOP_MARKET", r"stop[ _-]?market|(?:ستوب|وقف)\s+(?:ماركت|فوري)"),
        ("STOP_LIMIT", r"stop[ _-]?limit|(?:ستوب|وقف)\s+محدد"),
        ("BREAKOUT", r"break[ _-]?out|اختراق"),
        ("LIMIT", r"limit|محدد"),
        ("MARKET", r"market|فوري"),
    )
)


def _order_mentions(s: str) -> list:
    """[(type, start, end)] non-overlapping, earliest first; at one start the
    longest named phrase wins, so compounds shadow the words inside them."""
    out, pos = [], 0
    while pos < len(s):
        best = None
        for name, pattern in _ORDER_MENTIONS:
            m = pattern.search(s, pos)
            if m and (best is None or m.start() < best[1]
                      or (m.start() == best[1] and m.end() > best[2])):
                best = (name, m.start(), m.end())
        if best is None:
            break
        out.append(best)
        pos = best[2]
    return out


def _order_evidence_names(text_n: str, claimed: str, evidence: str) -> bool:
    """The quoted evidence itself names exactly the claimed order type, and
    some occurrence of it in the message is that same mention there — not
    the tail of a longer named type (STOP MARKET quoted as MARKET)."""
    ev = _norm(evidence)
    if not ev or ev not in text_n:
        return False
    if {name for name, _, _ in _order_mentions(ev)} != {claimed}:
        return False
    mentions = _order_mentions(text_n)
    start = text_n.find(ev)
    while start != -1:
        end = start + len(ev)
        inside = [name for name, a, b in mentions if a < end and start < b]
        if inside and set(inside) == {claimed}:
            return True
        start = text_n.find(ev, start + 1)
    return False


def order_type_evidence_valid(text: str, claimed: str, evidence: str) -> bool:
    """Shared gate for every reader path: the reading's quoted evidence must
    occur verbatim in the original text and name exactly the claimed type
    (reviewer HOLD 19722). It validates only; it never writes a value."""
    return _order_evidence_names(_norm(text), claimed, evidence or "")


def _text_number_roles(text_n: str) -> tuple:
    """(plain, multiples): every number in the message, split by role. A number carries the gain sign
    when it is written '2x', 'x2' or '2\u00d7' (folded to x by _norm); percentages and labels are not numbers."""
    s = _PCT.sub(" ", _LABEL.sub(" ", text_n))
    plain, multiples = set(), set()
    for m in _NUM.finditer(s):
        d = _to_decimal(m.group(1))
        if d is None:
            continue
        d = d * {"k": 1000, "m": 1000000, "b": 1000000000}.get(m.group(2), 1)
        (multiples if m.group(0).endswith("x") else plain).add(d)
    for m in _MULT_PFX.finditer(s):
        d = _to_decimal(m.group(1))
        if d is not None:
            multiples.add(d)
    return plain, multiples


def _unpriced_entry_in_text(text: str) -> bool:
    """An Entry line with no price ('Entry: right here', 'Entry 2 - CMP', 'enter at market', a bare 'Entry - first leg')
    is an unpriced leg even when the reader never says so. A number on the same line prices it, except for the
    always-unpriced markers 'right here', 'CMP' and 'at market'; 'now' alone is covered by the no-number case."""
    lines = str(text or "").splitlines()
    for i, raw in enumerate(lines):
        ln = _norm(raw)
        if _ENTRY_WORD.search(ln) and _UNPRICED_MARK.search(ln):
            # "Entry CMP 1842": a real price beside the marker makes it a pending order at that price (owner 59212842);
            # a leg ordinal ("Entry 2 - CMP") or a percent is not a price.
            rest = _NUM.search(_PCT.sub(" ", _LABEL.sub(" ", ln)))
            if rest is None:
                return True
            continue
        if _ENTRY_LINE.match(ln):
            if _ENTRY_HEADER.match(ln):
                # a bare "Entry:" header whose priced legs sit on the next line is not an unpriced leg
                nxt = next((_norm(x) for x in lines[i + 1:] if x.strip()), "")
                if _NUM.search(_PCT.sub(" ", _LABEL.sub(" ", nxt))):
                    continue
            return True
    return False


def _price_failures(text_n: str, label: str, prices: list, evidence: str, out: list) -> None:
    prices = [p for p in prices if p is not None]
    if not prices:
        return
    if not _evidence_in_text(text_n, evidence):
        out.append(Failure("NO_EVIDENCE", label, "give the exact words from the message that state this value"))
        return
    if len(_norm(evidence)) > MAX_EVIDENCE:
        out.append(Failure("EVIDENCE_TOO_LONG", label, f"evidence must be one short phrase of at most {MAX_EVIDENCE} characters"))
        return
    for m in _MULT_SFX.finditer(_norm(evidence)):
        d = _to_decimal(m.group(1))
        if d is not None and d * {"k": 1000, "m": 1000000, "b": 1000000000}.get(m.group(2), 1) in prices:
            out.append(Failure("X_NOT_PRICE", label, f"'{m.group(1)}x' is a gain multiple, never a price"))
            return
    for m in _MULT_PFX.finditer(_norm(evidence)):
        d = _to_decimal(m.group(1))
        if d is not None and d in prices:
            out.append(Failure("X_NOT_PRICE", label, f"'x{m.group(1)}' is a gain multiple, never a price"))
            return
    plain, multiples = _text_number_roles(text_n)
    for p in prices:
        if p in multiples and p not in plain:
            out.append(Failure("X_NOT_PRICE", label, f"{p} appears in the message only as a gain multiple, never as a price"))
            return
    cands = _candidates(evidence)
    for p in prices:
        if p not in cands:
            out.append(Failure("VALUE_NOT_IN_EVIDENCE", label, f"{p} does not appear in your evidence; an ordinal such as 'Entry 1', a label or a percentage is not a price"))
            return
    if set(cands) != set(prices):
        out.append(Failure("EVIDENCE_NOT_BOUND", label, "your evidence holds other numbers than this value; quote only the words stating it"))


_LABELLED_ORDER_SELECTOR = re.compile(
    r"(?:order[ _-]?type|order|نوع الطلب|نوع الأمر)\s*[:：=]\s*"
    r"(?:stop[ _-]?market|limit|market|breakout)(?!\w)", re.I)


def labelled_order_selector(text: str) -> Optional[str]:
    """The author's exact labelled order-type selector words, or None.

    One shared detector for every reader path's re-ask gate: a reading
    that drops a stated selector is incomplete and the AI is re-asked
    with these exact words quoted back. It never writes the order_type
    value into any reading — the AI alone carries it (owner principle
    2026-12-31)."""
    found = _LABELLED_ORDER_SELECTOR.search(text or "")
    return found.group(0) if found else None


def verify(text: str, r: Reading) -> list:
    """Format, evidence, arithmetic and geometry only. Nothing here proposes or corrects a value."""
    out: list = []
    t = _norm(text)
    if r.signal_count >= 2:
        out.append(Failure("MULTIPLE_PLANS", "signal_count",
                           "the message holds more than one trade plan; never reduce it to the first one"))
    if r.stop_close == "UNRESOLVED":
        out.append(Failure("STOP_CLOSE_UNRESOLVED", "stop_close",
                           "a close-conditioned stop is stated but its frame cannot be resolved; it is not a plain touch stop"))
    elif r.stop_close:
        # A close-conditioned stop must be backed by words the message really
        # contains. A mismatch is a named conflict: the stated condition is
        # kept, never silently deleted into a plain touch stop.
        _sc = r.raw.get("stop_close") if isinstance(r.raw, dict) else None
        _ev = _norm(str(_sc.get("evidence") or "")) if isinstance(_sc, dict) else ""
        if not (_ev and _evidence_in_text(t, _ev) and _close_phrase_matches(_ev, r.stop_close)):
            out.append(Failure("STOP_CLOSE_FRAME_CONFLICT", "stop_close",
                               "the stop-close frame does not match the words quoted for it; re-read the stated frame"))
    if r.kind == "ANALYSIS":
        if _PLAN_WORDS.search(t) and _numbers_present(t):
            out.append(Failure("NOT_SIGNAL_SUSPECT", "message_kind", "the message holds entry/stop/target words with numbers; re-read it and say whether it is a trade plan"))
        return out
    if r.kind in ("UPDATE", "CLOSED_REPORT", "TEST", "SHOWCASE", "TARGET_HIT") and not r.entries and r.stop_loss is None and not r.targets:
        return out                      # a status message that carries no trade values: nothing to verify
    if not r.asset:
        out.append(Failure("MISSING", "asset", "no asset given"))
    else:
        base = re.sub(r"(usdt|usdc|busd|usd|perp)$", "", r.asset.lower()) or r.asset.lower()
        if not _evidence_in_text(t, r.asset_evidence) or base not in _norm(r.asset_evidence):
            out.append(Failure("NO_EVIDENCE", "asset", "quote the words naming the asset, exactly as written"))
    if not r.entries:
        out.append(Failure("MISSING", "entries", "no entry price given"))
    if isinstance(r.raw, dict) and r.raw.get("unpriced_entries"):
        out.append(Failure("UNPRICED_ENTRY", "entries", "an entry leg states no price ('right here', 'CMP', 'at market'); the priced legs alone are not the whole plan"))
    elif _unpriced_entry_in_text(text):
        out.append(Failure("UNPRICED_ENTRY", "entries", "an entry line states no price ('right here', 'CMP', 'at market'); the priced legs alone are not the whole plan"))
    for i, e in enumerate(r.entries, 1):
        _price_failures(t, f"entries[{i}]", [e["price"], e["price_to"]], e["evidence"], out)
    if r.stop_loss is None:
        out.append(Failure("MISSING", "stop_loss", "no stop loss given"))
    _price_failures(t, "stop_loss", [r.stop_loss], r.stop_evidence, out)
    if not r.targets:
        out.append(Failure("MISSING", "targets", "no target prices given"))
    for i, tg in enumerate(r.targets, 1):
        if tg.get("price") is None:
            # Stated target without a price: position kept, price absent.
            out.append(Failure("TARGET_PRICE_MISSING", f"targets[{i}]",
                               "this target states no price; keep its position and leave the price null, never invent one"))
    for i, tg in enumerate(r.targets, 1):
        _price_failures(t, f"targets[{i}]", [tg["price"], tg["price_to"]], tg["evidence"], out)
    if r.side:
        ev = _norm(r.side_evidence)
        if r.side_source == SIDE_STATED:
            lo, sh = _word_in(_LONG, ev), _word_in(_SHORT, ev)
            if not _evidence_in_text(t, ev) or not (lo or sh) or not _word_in(_LONG + _SHORT, t):
                out.append(Failure("SIDE_NOT_STATED", "side", "the message states no direction word there; return side null or mark the source accordingly"))
            elif lo and sh:
                out.append(Failure("SIDE_AMBIGUOUS", "side", "your evidence holds both a long and a short word"))
            elif (r.side == "LONG") != lo:
                out.append(Failure("SIDE_EVIDENCE_MISMATCH", "side", "your side does not match the direction word in your evidence"))
    if r.market and (not _evidence_in_text(t, r.market_evidence) or not _MARKET.search(_norm_lines(r.market_evidence)) or not _MARKET.search(_norm_lines(text))):
        out.append(Failure("MARKET_NOT_STATED", "market", "a market is accepted only when the message names it"))
    _selector = None if r.order_type else labelled_order_selector(text)
    if _selector:
        # A labelled selector states the order type in the author's own
        # words; a reading that drops it is incomplete, so the AI is
        # re-asked. Quote the author's exact selector words back (live
        # 2026-12-31: the generic note alone left both literal samples
        # dropped through every re-ask) and name the JSON shape; the
        # checker still writes no value itself — the AI carries it.
        out.append(Failure("ORDER_TYPE_DROPPED", "order_type",
                           f"the message states the labelled selector '{_selector}'; "
                           "return order_type as {\"value\": <that stated type>, "
                           f"\"evidence\": \"{_selector}\"}} — never null, never drop it"))
    if r.order_type:
        # Evidence-bound like market: the quoted words must be in the message
        # and name this order type itself — not a longer named type that
        # merely contains its word (STOP MARKET is not MARKET evidence);
        # the checker never substitutes another.
        if not _order_evidence_names(t, r.order_type, r.order_type_evidence):
            out.append(Failure("ORDER_TYPE_NOT_STATED", "order_type",
                               "an order type is accepted only when the message names it; quote its exact words or return it null"))
    if r.leverage is not None and not (_evidence_in_text(t, r.leverage_evidence) and Decimal(r.leverage) in _candidates(r.leverage_evidence)):
        out.append(Failure("LEVERAGE_DROPPED", "leverage", "no usable evidence; leverage is dropped", blocking=False))
    if r.leverage is not None and r.leverage > MAX_STATED_LEVERAGE:
        out.append(Failure("LEVERAGE_UNUSUAL", "leverage", f"stated leverage is above the exchange maximum ({MAX_STATED_LEVERAGE}x); confirm the exact leverage, never clamp it", blocking=False))
    allp = (r.entries and all(e["price"] is not None for e in r.entries) and r.stop_loss is not None
            and r.targets and all(tg["price"] is not None for tg in r.targets))
    if allp and r.side:
        ep = [p for e in r.entries for p in (e["price"], e["price_to"]) if p is not None]
        lo_e, hi_e = min(ep), max(ep)
        tp = [x["price"] for x in r.targets]
        tpall = [p for x in r.targets for p in (x["price"], x["price_to"]) if p is not None]
        ok = (r.stop_loss < lo_e and all(p > hi_e for p in tpall)) if r.side == "LONG" else (r.stop_loss > hi_e and all(p < lo_e for p in tpall))
        if not ok:
            out.append(Failure("GEOMETRY", "side", f"{r.side} needs the stop on the loss side of every entry and every target on the profit side; stop={r.stop_loss}, entries={lo_e}..{hi_e}, targets={min(tpall)}..{max(tpall)}"))
        elif (tp != sorted(tp)) if r.side == "LONG" else (tp != sorted(tp, reverse=True)):
            out.append(Failure("TARGET_ORDER", "targets", "targets are not in progressive order; re-read their order"))
    elif not r.side and r.kind == "SIGNAL":
        out.append(Failure("SIDE_MISSING", "side", "no direction in your answer; fill it only if the message itself states it, otherwise leave it null"))
    ents = [(e["price"], e["price_to"]) for e in r.entries]
    if len(set(ents)) != len(ents):
        out.append(Failure("DUPLICATE_ENTRY", "entries", "two entries have the same price; re-read them"))
    for name, rows in (("entries", r.entries), ("targets", r.targets)):
        for index, row in enumerate(rows, 1):
            if row.get("pct") is not None:
                ev = _norm(row.get("evidence"))
                stated = [_to_decimal(m.group(1)) for m in _PCT_FIG.finditer(ev)]
                if not _evidence_in_text(t, ev) or row["pct"] not in stated:
                    out.append(Failure("PCT_NOT_IN_EVIDENCE", f"{name}[{index}].pct", "the percentage is not in the quoted evidence; quote its exact words with the level, or return pct null"))
                elif len(stated) > 1:
                    share = _share_pct(ev)
                    if share is None or row["pct"] != share:
                        out.append(Failure("PCT_AMBIGUOUS", f"{name}[{index}].pct", "the evidence holds several percentages; the share is only the figure after the package sign or the word 'each'; re-read it, or return pct null"))
        pcts = [x["pct"] for x in rows if x["pct"] is not None]
        if name == "targets" and pcts and len(pcts) != len(rows):
            out.append(Failure("PARTIAL_TARGET_PCTS", name, "some targets state a percentage and others do not; re-read the stated percentages, never fill an unstated remainder"))
        if pcts and len(pcts) == len(rows) and sum(pcts) != Decimal(100):
            out.append(Failure("PCT_SUM", name, f"stated percentages add up to {sum(pcts)}, not 100; re-read them"))
    return out


def _numbers_present(t: str) -> bool:
    return any(True for _ in _NUM.finditer(_PCT.sub(" ", t)))


Feedback = Optional[str]
AiCall = Callable[[str, Feedback], Awaitable[dict]]
_NO_REPLY = object()  # sentinel: the provider never answered (None is a real, malformed reply)


def _blocking(fs: list) -> list:
    return [f for f in fs if f.blocking]


def entry_weight_failure(code: Any, field_name: Any) -> bool:
    """True only for an entry-weight conflict (never a target share, never a
    price): the stated entry percentages do not sum to 100, or a weight is
    not bound to / is ambiguous in its evidence phrase. Prices are verified
    separately, so this alone must not fail the whole reading."""
    code, field_name = str(code or ""), str(field_name or "")
    if code == "PCT_SUM":
        return field_name == "entries"
    return code in {"PCT_NOT_IN_EVIDENCE", "PCT_AMBIGUOUS"} and bool(
        re.fullmatch(r"entries\[\d+\]\.pct", field_name))


async def read_single_truth(text: str, ai_call: AiCall, *, max_reasks: int = 2,
                            provider_retries: int = 2, provider_backoff=(1.0, 3.0),
                            deadline: float = 75.0, clock=time.monotonic) -> Outcome:
    """One reading, re-asked on a failed check. Never falls back to another reader.
    Transient provider errors are retried with backoff; permanent ones and the total
    deadline become PENDING at once, never a guessed reading."""
    started = clock()
    feedback: Feedback = None
    reading: Optional[Reading] = None
    failures: list = []
    for attempt in range(1, max_reasks + 2):
        if clock() - started >= deadline:
            return Outcome(PENDING, reading, failures, attempt, error="deadline")
        reply = _NO_REPLY
        last_error: Optional[Exception] = None
        for wait in (0.0,) + tuple(provider_backoff)[:provider_retries]:
            if clock() - started >= deadline:
                last_error = AiProviderError("deadline")
                break
            if wait:
                await asyncio.sleep(wait)
            try:
                remaining = max(0.0, deadline - (clock() - started))
                reply = await asyncio.wait_for(ai_call(text, feedback), timeout=min(45.0, remaining))
                break
            except AiProviderError as exc:
                last_error = exc
                if not exc.transient:
                    break
            except (asyncio.TimeoutError, TimeoutError):
                last_error = AiProviderError("timeout")
        if reply is _NO_REPLY:
            hint = getattr(last_error, "retry_after_seconds", None)
            error = f"rate_limited:{hint}" if hint is not None else str(last_error)
            return Outcome(PENDING, reading, failures, attempt, error=error)
        try:
            new_reading = parse_reading(reply)
        except ValueError as exc:
            # A failed re-read never erases a partial reading already saved.
            if reading is None:
                failures = [Failure("SCHEMA", "reply", str(exc))]
            else:
                failures = failures or [Failure("SCHEMA", "reply", str(exc))]
            feedback = "Your last answer could not be read: " + str(exc) + ". Answer again with the required JSON."
            continue
        reading = new_reading
        failures = verify(text, reading)
        hard = _blocking(failures)
        if not hard:
            if reading.kind == "SIGNAL" and any(f.code == "LEVERAGE_DROPPED" for f in failures):
                reading.leverage, reading.leverage_evidence = None, ""
            return Outcome(NOT_SIGNAL if reading.kind in ("ANALYSIS", "TEST", "SHOWCASE") else READ, reading, failures, attempt)
        if (attempt > max_reasks and reading.kind == "SIGNAL" and len(reading.entries) >= 2
                and all(e.get("price_to") is None for e in reading.entries)
                and all(entry_weight_failure(f.code, f.field) for f in hard)):
            # Re-asked and the entry-weight conflict remains, but every price
            # is proven: not a reading failure. Accept for the path with the
            # conflict flagged money-only (official PnL/R blocked, outside
            # the denominator); the weights stay exactly as read.
            from dataclasses import replace as _replace
            reading.entry_weights_conflicting = True
            if any(f.code == "LEVERAGE_DROPPED" for f in failures):
                reading.leverage, reading.leverage_evidence = None, ""
            failures = [_replace(f, blocking=False) if entry_weight_failure(f.code, f.field) else f
                        for f in failures]
            return Outcome(READ, reading, failures, attempt)
        feedback = ("Your last reading failed these checks. Re-read the message and answer again with evidence; "
                    "do not guess values the message does not state:\n" + "\n".join(f.question() for f in hard))
    return Outcome(NEEDS_REVIEW, reading, _blocking(failures), max_reasks + 1)
