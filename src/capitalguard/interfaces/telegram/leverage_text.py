"""Read a leverage value from a trade message, display only.

Accepts "20x", "x20", "20X", "leverage 20", "lev: 20", "رافعة 20", "الرافعة: 20x". If the text names more than one
different value, nothing is returned: an unclear leverage is never guessed. Range 1..1000.
"""
import re

_AR_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")
_NOT_LEVERAGE_AFTER = r"(?!\s*(?:reward|risk|rr\b|profit|gain|target|targets|tp\d?|tps|move|return|payout))"
_NOT_LEVERAGE_BEFORE = r"(?<!tp\d\s)(?<!tp\s)(?<!target\s)(?<!targets\s)"
_CONTEXT_BEFORE = re.compile(r"(reward|risk|rr|profit|gain|target|targets|tp\d?)\W*(\d+\W*)?$", re.IGNORECASE)
_PATTERNS = (
    re.compile(_NOT_LEVERAGE_BEFORE + r"(?<![\w.])(\d{1,4})\s*[xX×](?![\w])" + _NOT_LEVERAGE_AFTER, re.IGNORECASE),
    re.compile(_NOT_LEVERAGE_BEFORE + r"(?<![\w])[xX×]\s*(\d{1,4})(?![\w.])" + _NOT_LEVERAGE_AFTER, re.IGNORECASE),
    re.compile(r"(?:leverage|lev|الرافعة|رافعة)\s*[:=]?\s*[xX×]?\s*(\d{1,4})", re.IGNORECASE),
)


_RANGE = re.compile(r"(?<![\w.])(\d{1,4})\s*[-–]\s*(\d{1,4})\s*[xX×](?![\w])", re.IGNORECASE)


def extract_leverage(text) -> str | None:
    if not text:
        return None
    clean = str(text).translate(_AR_DIGITS)
    values = set()
    for pattern in _PATTERNS:
        for match in pattern.finditer(clean):
            if pattern is not _PATTERNS[2] and _CONTEXT_BEFORE.search(clean[max(0, match.start() - 14):match.start()]):
                continue
            value = int(match.group(1))
            if 1 <= value <= 1000:
                values.add(value)
    # Owner batch 63130801: a stated range ("10-20x") is shown as stated, never collapsed to one end. A range whose
    # endpoints are the only values wins; any other stated value makes the leverage unclear (never guessed).
    ranges = {(int(a), int(b)) for a, b in _RANGE.findall(clean) if 1 <= int(a) < int(b) <= 1000}
    if len(ranges) == 1:
        r = next(iter(ranges))
        if not {v for v in values if v not in r}:
            return f"{r[0]}-{r[1]}x"
        return None
    if ranges:
        return None
    if len(values) != 1:
        return None
    return f"{values.pop()}x"


def format_leverage_label(value) -> str:
    """One x only, whichever side it was written on: "5x", "x5", "×5" and a
    bare 5 all render "5x" — never "x5x" or "5xx". A range keeps its ends."""
    text = str(value).strip()
    if text[:1] in ("x", "X", "×"):
        text = text[1:].lstrip()
    if text[-1:] in ("x", "X", "×"):
        text = text[:-1].rstrip()
    return text + "x"


# --- leverage as evidence of a FUTURES market (stricter than the display reader above) ---
MARKET_LEVERAGE_MAX = 125
_LEV_WORD = re.compile(r"(?:leverage|lev\b|الرافعة|رافعة|cross|isolated|كروس|معزول)", re.IGNORECASE)
_LEV_NUM_NEAR_WORD = (
    re.compile(r"(?:leverage|lev|الرافعة|رافعة)\s*[:=]?\s*[xX×]?\s*(\d{1,4})(?![\d.])", re.IGNORECASE),
    re.compile(r"(?:cross|isolated|كروس|معزول)\s*[:=]?\s*[xX×]?\s*(\d{1,4})\s*[xX×]?(?![\d.])", re.IGNORECASE),
    re.compile(r"(?<![\w.])(\d{1,4})\s*[xX×]\s*(?:cross|isolated|leverage|كروس|معزول)", re.IGNORECASE),
)
_SIDE_OR_PAIR = re.compile(r"(?:\blong\b|\bshort\b|\bbuy\b|\bsell\b|شراء|بيع|لونج|شورت|#\s*[A-Za-z0-9]{2,12}(?:USDT|USD|BUSD|USDC)?\b)", re.IGNORECASE)
_PROMO_BEFORE = re.compile(r"(?:target|targets|tp\d?|reward|risk|profit|potential|expect\w*|gain|return|payout|upside|up\s*to|rr|الهدف|أهداف|اهداف|ربح|مخاطرة)\W*(?:\d+\W*)?$", re.IGNORECASE)
_PROMO_AFTER = re.compile(r"^\s*(?:profit|gem|reward|return|gain|move|upside|potential|payout|risk|ربح|مخاطرة)", re.IGNORECASE)
_BARE_NX = re.compile(r"(?<![\w.])(?:(\d{1,4})\s*[xX×](?![\w-])|[xX×]\s*(\d{1,4})(?![\w.-]))")


def valid_leverage(value) -> int | None:
    """A leverage from any source (text or AI reading) counts only as an integer 1..125."""
    try:
        n = int(float(str(value).lower().replace("x", "").strip()))
    except (TypeError, ValueError):
        return None
    return n if 1 <= n <= MARKET_LEVERAGE_MAX else None


def strict_leverage(value) -> int | None:
    """valid_leverage for typed input surfaces: same integer 1..125 rule, but refused instead of
    adjusted — a fractional value ("20.9") is never truncated, and an "x" is a unit marker only:
    a single leading or trailing x/× is accepted ("20x", "x20"), anything else with an x inside
    or more than one x ("2x0", "x2x") is refused. Typed input is never adjusted, only rejected."""
    s = str(value).strip().lower()
    if s.startswith(("x", "×")):
        s = s[1:].strip()
    elif s.endswith(("x", "×")):
        s = s[:-1].strip()
    if not re.fullmatch(r"-?\d+", s):
        return None
    return valid_leverage(s)


_HEADER_WORDS = {"long", "short", "buy", "sell", "شراء", "بيع", "لونج", "شورت", "signal", "futures", "perp"}
_SYMBOL = re.compile(r"^#?[A-Za-z0-9]{2,12}(?:/?(?:USDT|USD|BUSD|USDC)(?:\.P|PERP)?)?$")


def _header_only(line: str, asset_base: str | None = None) -> bool:
    """True only when, after removing the pair, side word, hashtag, emoji and separators, just one Nx is left
    (at most 6 tokens, no other words): a header like "SHORT • 20x", never free prose that mentions an Nx."""
    tokens = re.findall(r"[#\w/.]+", _BARE_NX.sub(" NX ", line))
    if tokens.count("NX") != 1 or len(tokens) > 6:
        return False
    bare_seen = False
    for t in tokens:
        if t == "NX" or t.lower() in _HEADER_WORDS:
            continue
        if _SYMBOL.match(t) and (t.startswith("#") or "/" in t or t.upper().endswith(("USDT", "USD", "BUSD", "USDC"))):
            continue
        # a bare caps token is a symbol only if it IS the base of the parser's asset for this message
        if asset_base and t == asset_base and not bare_seen:
            bare_seen = True
            continue
        return False
    return True


def market_leverage(text, asset=None) -> int | None:
    """Leverage that is evidence the message is about a futures trade: written with a leverage word
    (leverage / رافعة / Cross / Isolated), or as a bare Nx on the signal header line (the line with the side or the
    pair) that is not a target, reward, risk or promotion phrase. One consistent value, 1..125, else None."""
    if not text:
        return None
    clean = str(text).translate(_AR_DIGITS)
    base = re.sub(r"(?:USDT|USDC|BUSD|USD)$", "", str(asset or "").upper().replace("/", "")) or None
    values: set[int] = set()
    for line in clean.splitlines():
        found_with_word = False
        for pattern in _LEV_NUM_NEAR_WORD:
            for m in pattern.finditer(line):
                n = valid_leverage(m.group(1))
                if n is not None:
                    values.add(n)
                    found_with_word = True
        if found_with_word or not _SIDE_OR_PAIR.search(line) or not _header_only(line, base):
            continue
        for m in _BARE_NX.finditer(line):
            if _PROMO_BEFORE.search(line[max(0, m.start() - 18):m.start()]) or _PROMO_AFTER.search(line[m.end():m.end() + 14]):
                continue   # inside a target / reward / risk / promotion phrase: never leverage
            n = valid_leverage(m.group(1) or m.group(2))
            if n is not None:
                values.add(n)
    return values.pop() if len(values) == 1 else None
