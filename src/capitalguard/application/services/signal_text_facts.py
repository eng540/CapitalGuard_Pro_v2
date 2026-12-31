"""Deterministic evidence facts from the source text (no AI, no network):
explicit-suffix unit expansion, entry zone, close-conditioned stop.

The AI alone interprets/reads/analyzes (owner 2026-12-22 19:52); this module
is system logic only: it expands a value ONLY when the source token itself
carries an explicit k/M/B (or Arabic thousand) suffix, in every price
position (entry, entry leg, zone edge, target, stop). A bare number is
never multiplied by guessing its scale against another price, and no
general expansion flag gates the explicit suffix. Every value returned
comes from a token in the text, with its span."""
from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

_AR = str.maketrans("٠١٢٣٤٥٦٧٨٩٫٬", "0123456789.,")
_UNIT = r"(?:(?-i:[kKMB])|ك|الف|ألف|آلاف|الاف|الآف)"
_MULTIPLIER = {"k": 1000, "K": 1000, "M": 1000000, "B": 1000000000}
_N = r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
_DASH = r"\s*(?:-|–|—|~|to|إلى|الى|حتى)\s*"
# "89-93K" / "89 - 93 الف": one shared unit for both ends. Checked before the single-number pattern.
_RANGE = re.compile(rf"(?<![\w.])({_N})\s*({_UNIT})?{_DASH}({_N})\s*({_UNIT})?(?![\w])", re.IGNORECASE)
_SINGLE = re.compile(rf"(?<![\w.])({_N})\s*({_UNIT})?(?![\w])", re.IGNORECASE)
_STOP_WORDS = re.compile(r"stop\s*loss|stoploss|\bsl\b|\bstop\b|وقف|ستوب|الوقف", re.IGNORECASE)
_OTHER_ROLE = re.compile(r"targets?|tp\s*\d*|tgt|take\s*profit|هدف|اهداف|أهداف|الهدف|stop|sl\b|وقف|ستوب", re.IGNORECASE)
_ENTRY_WORDS = re.compile(r"entry|enter|buy|sell|دخول|الدخول|شراء|بيع|منطقة", re.IGNORECASE)
_TF = {"daily": "DAILY", "weekly": "WEEKLY", "monthly": "MONTHLY", "يومي": "DAILY", "اسبوعي": "WEEKLY", "أسبوعي": "WEEKLY",
       "شهري": "MONTHLY", "4h": "H4", "h4": "H4", "1h": "H1", "h1": "H1", "1d": "DAILY", "d1": "DAILY", "hourly": "H1", "ساعة": "H1"}
_ABOVE = ("above", "over", "beyond", "فوق", "أعلى", "اعلى")
_BELOW = ("below", "under", "تحت", "أسفل", "اسفل", "بتحت")
_STOP_CTX = re.compile(r"stop(?:\s*loss)?|\bsl\b|invalid\w*|fails?|وقف|ستوب|الوقف|يفشل|ويفشل|فشل|خسارة", re.IGNORECASE)
_CLOSE_TF_BEFORE = re.compile(r"(?:daily|weekly|monthly|4h|h4|1h|h1|1d|d1|يومي|اسبوعي|أسبوعي|شهري)", re.IGNORECASE)
_CLOSE = re.compile(
    rf"(?P<tf1>daily|weekly|monthly|4h|h4|1h|h1|1d|d1|hourly)?\s*(?:candle\s*)?closes?\b\s*(?:on\s*(?:a\s*)?(?:daily|weekly|monthly|4h|h4|1h|h1|1d|d1)\s*)?(?P<dir>above|over|beyond|below|under)\s*(?P<num>{_N})\s*(?P<unit>{_UNIT})?"
    rf"|(?:[إا]غلاق|يغلق)\s*(?P<tf2>يومي|اسبوعي|أسبوعي|شهري|ساعة)?\s*(?P<dir2>فوق|أعلى|اعلى|تحت|أسفل|اسفل|بتحت)\s*(?P<num2>{_N})\s*(?P<unit2>{_UNIT})?",
    re.IGNORECASE,
)


def _d(s: str) -> Optional[Decimal]:
    try:
        return Decimal(s.replace(",", ""))
    except (InvalidOperation, ValueError):
        return None


def _mult(unit: Optional[str]) -> int:
    if not unit:
        return 1
    return _MULTIPLIER.get(unit, 1000)  # Arabic thousand words


def _x(v: Decimal, unit: Optional[str]) -> Decimal:
    return v * _mult(unit)


def price_tokens(raw: str) -> list[dict]:
    """Every number in the text as {span, literal, value, unit, multiplier}:
    value is the literal times its EXPLICIT suffix multiplier (k/K x1000,
    M x1e6, B x1e9, Arabic thousand x1000); a bare number keeps multiplier 1.
    A range may share one trailing suffix ("89-93K") or carry one per end
    ("45k-46k"); a suffix on the first end only expands that end alone.
    Lowercase m/b are not suffixes (15m is a timeframe, never 15 million).
    Spans refer to the digit-normalised text, which has the same length."""
    text = (raw or "").translate(_AR)
    out: list[dict] = []
    taken: list[tuple] = []
    for m in _RANGE.finditer(text):
        a, b = _d(m.group(1)), _d(m.group(3))
        if a is None or b is None:
            continue
        unit_a, unit_b = m.group(2), m.group(4)
        if unit_b and not unit_a:
            unit_a = unit_b  # shared trailing suffix covers both ends
        taken.append(m.span())
        out.append({"span": [m.start(1), m.end(1)], "literal": a, "value": _x(a, unit_a),
                    "unit": bool(unit_a), "multiplier": _mult(unit_a), "range_end": False})
        out.append({"span": [m.start(3), m.end(3)], "literal": b, "value": _x(b, unit_b),
                    "unit": bool(unit_b), "multiplier": _mult(unit_b), "range_end": True})
    for m in _SINGLE.finditer(text):
        if any(s <= m.start() < e for s, e in taken):
            continue
        v = _d(m.group(1))
        if v is not None:
            out.append({"span": [m.start(1), m.end(1)], "literal": v, "value": _x(v, m.group(2)),
                        "unit": bool(m.group(2)), "multiplier": _mult(m.group(2)), "range_end": False})
    return sorted(out, key=lambda t: t["span"][0])


def expand_value(raw: str, value: Any) -> tuple[Any, Optional[list]]:
    """AI gave `value`. When every text token equal to it carries the SAME
    explicit suffix, return (value x that suffix, span). A bare token with
    the same literal, or conflicting suffixes, keeps the value: ambiguous
    scale is named downstream, never guessed."""
    v = _d(str(value)) if value is not None else None
    if v is None:
        return value, None
    matches = [t for t in price_tokens(raw) if t["literal"] == v]
    if matches and all(t["unit"] for t in matches) and len({t["multiplier"] for t in matches}) == 1:
        return (v * matches[0]["multiplier"]), matches[0]["span"]
    return value, None


def entry_zone(raw: str) -> Optional[dict]:
    """The first range of two prices that sits under an entry marker (before the first stop marker), as
    {"low", "high", "span"} with units expanded. None when there is no range: a single entry is not a zone."""
    text = (raw or "").translate(_AR)
    stop = _STOP_WORDS.search(text)
    limit = stop.start() if stop else len(text)
    for m in _RANGE.finditer(text, 0, limit):
        window = text[max(0, m.start() - 45):m.start()]
        entry_hits = [x.start() for x in _ENTRY_WORDS.finditer(window)]
        other_hits = [x.start() for x in _OTHER_ROLE.finditer(window)]
        if not entry_hits or (other_hits and max(other_hits) > max(entry_hits)):
            continue  # the nearest marker before the range must be an entry marker
        a, b = _d(m.group(1)), _d(m.group(3))
        unit_a, unit_b = m.group(2), m.group(4)
        if unit_b and not unit_a:
            unit_a = unit_b
        if a is None or b is None or a == b:
            continue
        low, high = sorted((_x(a, unit_a), _x(b, unit_b)))
        around = text[max(0, m.start() - 1):m.end() + 1]
        if re.search(r"(?<![\d.])(?:\d{4}\s*[-/]\s*\d{1,2}\s*[-/]\s*\d{1,2}|\d{1,2}\s*[-/]\s*\d{1,2}\s*[-/]\s*\d{2,4})(?![\d.])", text[max(0, m.start() - 1):m.end() + 6]):
            continue  # a date, not a zone
        if low <= 0 or high / low > 3:
            continue  # ends of different magnitude are not one zone
        return {"low": low, "high": high, "span": [m.start(1), m.end(3)]}
    return None


def close_stop(raw: str) -> Optional[dict]:
    """A stop that fires on a candle CLOSE, not on touch: {"timeframe", "direction": ABOVE|BELOW, "price", "span"}.
    Never the same as a plain stop price: touching the level must not stop the trade out."""
    text = (raw or "").translate(_AR)
    m = None
    for cand in _CLOSE.finditer(text):
        pre = text[max(0, cand.start() - 30):cand.start()]
        sw = list(_STOP_CTX.finditer(pre))
        # a stop word shortly before, with no price in between ("stop 59000 and closes above 60000" is not a close stop)
        if (sw and not re.search(r"\d", pre[sw[-1].end():])) or _CLOSE_TF_BEFORE.search(text[cand.start():cand.end()]):
            m = cand
            break
    if m is None:
        return None
    tf_raw = (m.group("tf1") or m.group("tf2") or "").lower()
    direction = m.group("dir") or m.group("dir2")
    num = _d(m.group("num") or m.group("num2"))
    unit = m.group("unit") or m.group("unit2")
    if num is None:
        return None
    d = "ABOVE" if direction.lower() in _ABOVE else "BELOW"
    if not tf_raw:  # "stop on a daily close above": the timeframe sits before "close" or before the direction
        pre = text[max(0, m.start() - 25):m.start()].lower()
        tf_raw = next((k for k in _TF if k in pre), "")
    return {"timeframe": _TF.get(tf_raw, "UNSPECIFIED"), "direction": d, "price": _x(num, unit), "span": [m.start(), m.end()]}


def _norm(v: Any) -> Decimal:
    d = v if isinstance(v, Decimal) else Decimal(str(v))
    s = format(d, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return Decimal(s or "0")


def fix_units(raw: str, data: dict) -> tuple[dict, list]:
    """Explicit-suffix expansion of an AI reading in EVERY price position:
    entry, entry_high (zone edge), entry legs (entries/entry_levels),
    stop_loss and targets. Only a token carrying k/M/B (or Arabic thousand)
    in the source expands; a bare number is never rescaled by scale
    guessing, whatever the other prices look like. Returns (new data,
    notes). Never adds a value not already in the reading and the text."""
    notes: list = []
    out = dict(data)

    def one(field: str, value: Any) -> Any:
        v2, span = expand_value(raw, value)
        if span is not None:
            v2 = _norm(v2)
            notes.append({"field": field, "from": str(value), "to": str(v2), "basis": "UNIT_TOKEN"})
            return v2
        return value

    for field in ("entry", "entry_high", "stop_loss"):
        if out.get(field) is not None:
            out[field] = one(field, out[field])
    for key in ("entries", "entry_levels"):
        legs = out.get(key)
        if isinstance(legs, list) and legs:
            new_legs = []
            for leg in legs:
                if isinstance(leg, dict):
                    leg = dict(leg)
                    for f in ("price", "price_to"):
                        if leg.get(f) is not None:
                            leg[f] = one(f"{key}.{f}", leg[f])
                    new_legs.append(leg)
                else:
                    new_legs.append(one(key, leg))
            out[key] = new_legs
    targets = []
    for t in list(out.get("targets") or []):
        if isinstance(t, dict):
            t = dict(t)
            for f in ("price", "price_to"):
                if t.get(f) is not None:
                    t[f] = one(f"target.{f}" if f != "price" else "target", t[f])
            targets.append(t)
        else:
            targets.append(one("target", t))
    if targets:
        out["targets"] = targets
    return out, notes


# Explicit fields in the analyst's typed creation path, not mentions in prose.
_MARKET_LABEL = re.compile(r"(?:market|السوق|سوق)\s*[:：=]\s*(.+)", re.I)
# A standalone market label line needs no colon: "🪙 السوق Spot." / "السوق فوري" /
# "Market Spot" state the market as plainly as the colon form. The whole line
# must be the label and its value (an optional same-kind bilingual pair, as in
# the colon form), with only emoji/punctuation around them: prose that merely
# mentions a market, a negation, or a trailing word never matches.
_SPOT_VALUE = r"(?:spot|سبوت|الفوري|فوري)"
_FUTURES_VALUE = r"(?:futures|فيوتشر|العقود\s+الآجلة|عقود\s+آجلة)"
_MARKET_LABEL_LINE = re.compile(
    rf"[^\w]*(?:market|السوق|سوق)[^\w]+"
    rf"(?:(?P<spot>{_SPOT_VALUE})(?:[^\w]+{_SPOT_VALUE})?"
    rf"|(?P<futures>{_FUTURES_VALUE})(?:[^\w]+{_FUTURES_VALUE})?)"
    rf"[^\w]*", re.I)
_ORDER_LABEL = re.compile(r"(?:order[ _-]?type|order|نوع الطلب|نوع الأمر)\s*[:：=]\s*(.+)", re.I)
_MARKET_TOKEN = re.compile(r"spot|futures|سبوت|فوري|فيوتشر", re.I)
_ORDER_TOKEN = re.compile(r"stop[ _-]+market|limit|market|breakout|ستوب +ماركت|محدّد|محدد", re.I)
_HEADER = re.compile(r"(?:(?:#?\w+)\s+(?:LONG|SHORT)\s+)?"
                     rf"(?P<market>{_MARKET_TOKEN.pattern})\s+(?P<order>{_ORDER_TOKEN.pattern})", re.I)

_PIPE = re.compile(r"[|｜│]")
_DISPLAY_HEADER = re.compile(rf"#?\w+\s+(?P<market>{_MARKET_TOKEN.pattern})", re.I)
_SIDE_TOKEN = re.compile(r"LONG|SHORT", re.I)
_TYPED_DRAFT_HEADER = re.compile(
    rf"#?\w+\s+(?:(?:LONG|SHORT)(?:\s+(?:{_MARKET_TOKEN.pattern}))?"
    rf"|(?:{_MARKET_TOKEN.pattern})\s+(?:LONG|SHORT))"
    rf"(?:\s+(?:{_ORDER_TOKEN.pattern})"
    rf"|\s+(?:order[ _-]?type|order|نوع الطلب|نوع الأمر)\s*[:：=]\s*(?:{_ORDER_TOKEN.pattern}))?",
    re.I,
)
_DRAFT_PIPE_FIELD = re.compile(
    r"(?:entry\s*\d*|average|avg|stop(?:\s*loss)?|sl|tp\s*\d*|targets?)\s*[:：]\s*\S.*", re.I)


def typed_draft_reader_text(text: str) -> str:
    """Canonical whitespace for the explicit one-line analyst template only.

    This is not a signal classifier or a parser of financial values. Leave
    unknown tails, free-form posts and multi-line text untouched.
    """
    if len(text.splitlines()) != 1 or '\n' in text or '\r' in text:
        return text
    parts = [part.strip() for part in _PIPE.split(text)]
    if len(parts) < 2:
        return text
    if _TYPED_DRAFT_HEADER.fullmatch(parts[0]):
        heading, fields = parts[0], parts[1:]
    elif (len(parts) >= 4 and (market := _DISPLAY_HEADER.fullmatch(parts[0]))
          and _SIDE_TOKEN.fullmatch(parts[1]) and _ORDER_TOKEN.fullmatch(parts[2])):
        symbol = parts[0][:market.start('market')].rstrip()
        heading, fields = f"{symbol} {parts[1]} {market['market']} {parts[2]}", parts[3:]
    else:
        return text
    if not all(_DRAFT_PIPE_FIELD.fullmatch(part) or _MARKET_LABEL.fullmatch(part) or _ORDER_LABEL.fullmatch(part)
               for part in fields):
        return text
    return '\n'.join((heading, *fields))


_SIMPLE_AUTHOR_HEAD = re.compile(r'#?[A-Z0-9]{3,24}\s+(?:LONG|SHORT)', re.I | re.ASCII)
_SIMPLE_AUTHOR_MARKET_HEADER = re.compile(rf'#?[A-Z0-9]{{3,24}}\s+(?:LONG|SHORT)\s+(?P<market>{_MARKET_TOKEN.pattern})', re.I)
_SIMPLE_AUTHOR_STOP = re.compile(r'(?:stop(?:\s+loss)?|sl)\s*:\s*[0-9]+(?:\.[0-9]+)?', re.I)
_SIMPLE_AUTHOR_TARGET = re.compile(r'tp\s*[1-9][0-9]?\s*:\s*[0-9]+(?:\.[0-9]+)?@[0-9]+(?:\.[0-9]+)?%?', re.I)


def explicit_market_reader_input(text: str) -> str:
    """Supply a non-price entry marker for the author's narrow explicit MARKET template.

    The verified reader still decides whether the text is usable. Preserve the
    original author text, duplicate/conflicting terms and all unknown formats.
    """
    lines = [line.strip() for line in text.strip().splitlines()]
    if not 3 <= len(lines) <= 16 or not all(lines):
        return text
    market, order = explicit_market_and_order_type(text)
    if market is None or order != 'MARKET':
        return text
    if _SIMPLE_AUTHOR_HEAD.fullmatch(lines[0]):
        if len(lines) < 5 or not _MARKET_LABEL.fullmatch(lines[1]) or not _ORDER_LABEL.fullmatch(lines[2]):
            return text
        head, terms = f'{lines[0]} {market} MARKET', lines[3:]
    elif (header := _HEADER.fullmatch(lines[0])) and _SIMPLE_AUTHOR_HEAD.fullmatch(lines[0][:header.start('market')].strip()):
        head, terms = lines[0], lines[1:]
    else:
        return text
    if not 2 <= len(terms) <= 13 or not _SIMPLE_AUTHOR_STOP.fullmatch(terms[0]):
        return text
    if not all(_SIMPLE_AUTHOR_TARGET.fullmatch(term) for term in terms[1:]):
        return text
    return '\n'.join((head, 'Entry: MARKET', *terms))


_PIPE_HEADLINE = re.compile(
    rf"#?[A-Z0-9]{{3,24}}\s+(?:(?:LONG|SHORT)(?:\s+(?:{_MARKET_TOKEN.pattern}))?"
    rf"|(?:{_MARKET_TOKEN.pattern})\s+(?:LONG|SHORT))",
    re.I | re.ASCII)


def _selector_segments(line: str):
    parts = [field.strip() for field in _PIPE.split(line)]
    if len(parts) == 1:
        return parts
    if (_HEADER.fullmatch(parts[0]) or _MARKET_LABEL.fullmatch(parts[0])
            or _MARKET_LABEL_LINE.fullmatch(parts[0]) or _ORDER_LABEL.fullmatch(parts[0])):
        head, tail = parts[:1], parts[1:]
    elif len(parts) >= 3 and (market := _DISPLAY_HEADER.fullmatch(parts[0])) and (
            _SIDE_TOKEN.fullmatch(parts[1]) and _ORDER_TOKEN.fullmatch(parts[2])):
        # The printed compact form: BTCUSDT Spot | LONG | BREAKOUT.
        head, tail = [market['market'], parts[2]], parts[3:]
    elif (headline := _PIPE_HEADLINE.match(parts[0])) and (
            headline.end() == len(parts[0])
            or _ORDER_LABEL.fullmatch(parts[0][headline.end():].strip())
            or _ORDER_TOKEN.fullmatch(parts[0][headline.end():].strip())
            or _MARKET_LABEL.fullmatch(parts[0][headline.end():].strip())):
        # The one-line weighted template: "BTCUSDT LONG Futures
        # order_type=MARKET | Entry: ... | TP1: ... @50%" or the same
        # selector as its own pipe segment. The explicit label is a
        # stated value for the logic gate only; it never writes the
        # AI reading's order_type (owner principle 2026-12-31).
        rest = parts[0][headline.end():].strip()
        head = [parts[0][:headline.end()]] + ([rest] if rest else [])
        tail = parts[1:]
    else:
        return [line]  # do not turn loose words in prose into selectors
    return [*head, *(field for field in tail
                     if _MARKET_LABEL.fullmatch(field) or _MARKET_LABEL_LINE.fullmatch(field)
                     or _ORDER_LABEL.fullmatch(field))]


_FUTURES_WORD = re.compile(r"(?<![\w])(?:futures|فيوتشر|العقود\s+الآجلة|عقود\s+آجلة)(?![\w])", re.I)
_SPOT_WORD = re.compile(r"(?<![\w])(?:spot|سبوت|فوري)(?![\w])", re.I)
_SIDE_WORD = re.compile(r"(?<![\w])(?:LONG|SHORT|شراء|بيع)(?![\w])", re.I)
_NEGATION = re.compile(
    r"(?<![\w])(?:not|no|never|ليس|ليست|لا|غير|بدون)(?![\w])\s*(?:في|in)?\s*$", re.I)


def _market_kinds_in(value: str) -> set:
    """Market kinds the author stated positively; a negated mention
    ("LONG not Futures", "شراء ليس فيوتشر") is not a statement of that market."""
    kinds = set()
    for pattern, kind in ((_FUTURES_WORD, "Futures"), (_SPOT_WORD, "Spot")):
        negated_until = None
        for match in pattern.finditer(value):
            # A negation right before the market word negates it
            # ("not Futures", "ليس فيوتشر", "ليس في العقود الآجلة"), and a
            # bilingual pair is one phrase: "ليس في العقود الآجلة Futures"
            # negates the trailing English name too. The pair is joined by
            # separator characters only, however many ("   ", " / ").
            before = value[:match.start()].rstrip(" :：-–")
            joined = (negated_until is not None
                      and re.fullmatch(r"[\s/\\|·•\-–—()]+", value[negated_until:match.start()]))
            if _NEGATION.search(before) or joined:
                negated_until = match.end()
                continue
            kinds.add(kind)
            break
    return kinds


def stated_leverage(text: str) -> Optional[str]:
    """Leverage the author stated in words, or None.

    An explicit رافعة/leverage/lev keyword with one number wins; otherwise a
    bare Nx beside LONG/SHORT on the headline line. A range (10-20x) is
    ambiguous and stays unstated rather than picking an end.
    """
    raw = text or ""
    if re.search(r"[0-9]{1,3}\s*[-–]\s*[0-9]{1,3}\s*[xX×]", raw):
        return None
    keyword = re.search(
        r"(?:leverage|lev|رافعة|رافعه)\s*[:=\-–]?\s*([0-9]{1,3})\s*[xX×]?(?![\w])"
        r"|(?<![\w.])([0-9]{1,3})\s*[xX×]\s*(?:leverage|lev)(?![\w])",
        raw, re.I)
    value = None
    if keyword:
        value = next(g for g in keyword.groups() if g)
    else:
        for line in raw.splitlines():
            if _SIDE_WORD.search(line):
                headline = re.search(
                    r"(?<![\w])(?:LONG|SHORT|شراء|بيع)(?![\w])[^\w\n]{0,4}([0-9]{1,3})\s*[xX×](?![\w])"
                    r"|(?<![\w.])([0-9]{1,3})\s*[xX×][^\w\n]{0,4}(?:LONG|SHORT|شراء|بيع)(?![\w])",
                    line, re.I)
                if headline:
                    value = next(g for g in headline.groups() if g)
                break
    if value is None or int(value) <= 0:
        return None
    return str(int(value))


def explicit_market_and_order_type(text: str) -> tuple[Optional[str], Optional[str]]:
    """Explicit selectors in multiline and pipe-delimited analyst drafts.

    Retained ONLY as the narrow template gate for
    ``explicit_market_reader_input`` (formatting the author's explicit
    MARKET template for the one AI reader, which still decides the
    reading). Owner correction 2026-12-27: this detector has NO
    authority over the market/order_type fields — it must never write,
    replace or null the AI reading's market or order type, and no
    caller may install its result into a draft, preview or candle
    request. The engine refuses only a proven logical conflict
    (e.g. SHORT/leverage on Spot)."""
    markets, orders = set(), set()
    # Headline selector: the first non-empty line names a side and a market in
    # the author's own words (e.g. "BTCUSDT شراء LONG العقود الآجلة Futures").
    # That is an explicit statement, not prose; both kinds named = conflict.
    for line in text.splitlines():
        if line.strip():
            if _SIDE_WORD.search(line):
                markets |= _market_kinds_in(line)
            break
    for line in (segment for line in text.splitlines() for segment in _selector_segments(line.strip())):
        header = _HEADER.fullmatch(line)
        market_label, order_label = _MARKET_LABEL.fullmatch(line), _ORDER_LABEL.fullmatch(line)
        market_line = _MARKET_LABEL_LINE.fullmatch(line)
        compact = _SIMPLE_AUTHOR_MARKET_HEADER.fullmatch(line)
        m = header['market'] if header else compact['market'] if compact else market_label[1] if market_label else line
        o = header['order'] if header else order_label[1] if order_label else line
        if market_line:
            markets.add('Spot' if market_line['spot'] else 'Futures')
        elif _MARKET_TOKEN.fullmatch(m):
            markets.add('Spot' if m.lower() in {'spot', 'سبوت', 'فوري'} else 'Futures')
        elif market_label and not re.match(r"(?:not|ليس|لا)\b", market_label[1].strip(), re.I):
            # A labelled value may pair Arabic and English ("العقود الآجلة Futures").
            markets |= _market_kinds_in(market_label[1])
        if _ORDER_TOKEN.fullmatch(o):
            kind = re.sub(r"[ _-]+", "_", o.upper())
            orders.add({'ستوب_ماركت': 'STOP_MARKET', 'محدّد': 'LIMIT', 'محدد': 'LIMIT'}.get(kind, kind))
    return (next(iter(markets)) if len(markets) == 1 else None,
            next(iter(orders)) if len(orders) == 1 else None)


def draft_order_type_mentioned(text: str) -> bool:
    """Do-not-guess guard only (never writes a value): keep an order type the
    AI reading left unresolved — conflicting/malformed selector in the text —
    unresolved instead of guessing LIMIT from the numeric entry."""
    for raw in text.splitlines():
        for segment in [raw.strip(), *_selector_segments(raw.strip()), *[part.strip() for part in raw.split('|')]]:
            if _ORDER_LABEL.fullmatch(segment) or _HEADER.fullmatch(segment) or _ORDER_TOKEN.fullmatch(segment):
                return True
    return False


_ENTRY_FIELD = re.compile(
    r"^\s*(?:[^\w\s]+\s*)?(?:entries|entry\s+levels|entry|مستويات\s+الدخول|الدخول|دخول)"
    r"\s*(?P<index>[1-9][0-9]*)?\s*[:：=]\s*(?P<body>.+?)\s*$", re.I)
_ENTRY_LEVEL_ITEM = re.compile(
    r"\$?(?:\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)(?:(?-i:[kKMB]))?"
    r"(?:\s*@\s*\d+(?:\.\d+)?\s*%?|\s*\(\s*\d+(?:\.\d+)?\s*%\s*\)"
    r"|\s+\d+(?:\.\d+)?\s*%)?")
_ENTRY_SEPARATOR = re.compile(r"[\s,;؛،/·|]+")


def stated_multiple_entry_levels(text: str) -> bool:
    """True only when the author's own structured entry field writes two
    or more entry levels (``Entry: 48500 @50, 48400 @50``, repeated
    unnumbered ``Entry:`` fields one level each, ``Entry1:`` /
    ``Entry2:`` lines, pipe or multiline). Logic gate only, like
    ``explicit_market_and_order_type``: it never writes a level, a weight
    or an order type into any reading — it lets the preview name a
    stated-MARKET/multi-level conflict even when the AI reading collapsed
    the levels to one term or dropped ``order_type``. A single level and
    a single zone range (``Entry: 48500-48000``) are not multiple levels,
    and free prose is never parsed: the whole entry-field body must be
    level items and separators, nothing else."""
    indexed: set = set()
    unindexed_levels = 0
    for line in (text or "").translate(_AR).splitlines():
        for segment in _PIPE.split(line):
            field = _ENTRY_FIELD.fullmatch(segment.strip())
            if not field:
                continue
            if field["index"]:
                indexed.add(int(field["index"]))
                continue
            body, pos, levels = field["body"], 0, 0
            while pos < len(body):
                sep = _ENTRY_SEPARATOR.match(body, pos)
                if sep:
                    pos = sep.end()
                    continue
                item = _ENTRY_LEVEL_ITEM.match(body, pos)
                if not item:
                    levels = 0
                    break
                levels += 1
                pos = item.end()
            # Repeated unnumbered ``Entry:`` fields (one level per pipe
            # segment or line) are written levels too: count them
            # across fields, not only inside one field.
            unindexed_levels += levels
            if unindexed_levels >= 2:
                return True
    return len(indexed) >= 2
