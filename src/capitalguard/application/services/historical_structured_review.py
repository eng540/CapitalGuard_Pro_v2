"""Review-only source evidence for plan structures that a scalar replay can lose.

These checks never choose a price, market, or stop model. The source markers are
bounded and deliberately narrow. Incomplete/exotic formatting isn't promoted.
"""
import re
from decimal import Decimal, InvalidOperation

from capitalguard.application.services.stop_close_evidence import (
    normalize_stop_close, stop_line_close_frames,
)

_NUMBER = r"(?:\d{1,12}(?:\.\d{1,18})?)"
_PRICE = rf"(?:{_NUMBER}|[0-9]{{1,3}}(?:,[0-9]{{3}}){{1,3}}(?:\.[0-9]{{1,18}})?)"
_LEG = re.compile(
    rf"^\s*(?:entry|الدخول|دخول)\s*(?P<leg>[1-9][0-9]?)\s*[-:.–]\s*\$?"
    rf"(?P<price>{_NUMBER})(?:\s+(?P<cmp>CMP))?\s*"
    rf"(?:\(?\s*(?P<weight>{_NUMBER})\s*%\s*\)?)?\s*$", re.IGNORECASE,
)
_INDEXED = re.compile(r"^\s*(?:entry|الدخول|دخول)\s*([1-9][0-9]?)\s*[-:.–]", re.IGNORECASE | re.MULTILINE)
_TARGET_SHARE = re.compile(rf"(?<![\w.+-])({_NUMBER})\s*%\s*(?:each\b|per\s+target\b|لكل\s+هدف)", re.IGNORECASE)
_TARGET_PREFIX = r"[ \t]*(?:TP|target|الهدف)[ \t]*([1-9][0-9]?)(?![0-9])"
_TARGET_INDEX = re.compile(r"^" + _TARGET_PREFIX + r"(?=[ \t:.–-]|$)", re.IGNORECASE)
_TARGET_ROW = re.compile(
    rf"^{_TARGET_PREFIX}(?:[ \t]+TP\1(?![0-9]))?(?:[ \t]*[:.–-][ \t]*|[ \t]+)\$?({_PRICE})"
    rf"(?:[ \t]*(?:\(({_NUMBER})[ \t]*%\)|(?:·[ \t]*الحصة[ \t]*:[ \t]*)?({_NUMBER})[ \t]*%))?[ \t]*$", re.IGNORECASE,
)
_COMPACT_TARGETS = re.compile(
    rf"^[ \t]*(?:🎯[ \t]*)?(?:targets|أهداف|الأهداف)[ \t]*[:–-][ \t]*"
    rf"({_NUMBER}(?:[ \t]+[–-][ \t]+{_NUMBER})+)[ \t]*\(([^()]{{1,40}})\)[ \t]*$", re.IGNORECASE,
)

# A spaced slash is a boundary only before an explicit clause label. This does not
# split pair spellings (e.g. ASSET/USDT), stop framing (SL 10 / 1H), or numbers.
_CLAUSE_SPLIT = re.compile(
    r"[ \t]+/[ \t]+(?=(?:entr(?:y|ies)|targets?|tp\d{1,2}|stop(?:[ \t]*loss)?|sl|lev(?:erage)?|"
    r"الدخول|دخول|أهداف|الأهداف|الهدف|وقف|رافعة|الرافعة)(?![\w])|@[A-Za-z0-9_]{1,64}[ \t]*$)",
    re.IGNORECASE,
)
_LEVERAGE_CLAUSE = re.compile(r"^[ \t]*(?:lev(?:erage)?|رافعة|الرافعة)[ \t]*[:–-][ \t]*([1-9][0-9]{0,2})[ \t]*[x×][ \t]*$", re.IGNORECASE)


_BELOW = re.compile(r"\b(?:below|under)\b|تحت|أدنى|أقل", re.IGNORECASE)
_ABOVE = re.compile(r"\b(?:above|over)\b|فوق|أعلى|أكثر", re.IGNORECASE)
_THRESHOLD = re.compile(rf"(?:\b(?:below|under|above|over)\b|تحت|أقل من|فوق|أعلى من)\s+\$?({_NUMBER})(?![\d.])", re.IGNORECASE)


def _verified_target_shares(text: str, reading: dict) -> tuple[bool, str | None, str | None]:
    """Review check: each source row must bind one index/price/share to the same carried target.

    This does not parse a new executable target or reorder the AI record. Missing markers, mixed forms,
    duplicate numbers/prices, unbound weights and order disagreements are held for manual review.
    """
    text = text.translate(dict.fromkeys(map(ord, "\u2066\u2067\u2068\u2069")))
    lines = [line for line in text.splitlines() if _TARGET_INDEX.match(line)]
    each = _TARGET_SHARE.findall(text)
    each_claim = each[0] if len(each) == 1 else None
    if not each and not any("%" in line for line in lines):
        return True, None, None
    if len(each) > 1:
        return False, None, None
    matches = [_TARGET_ROW.fullmatch(line) for line in lines]
    if any(match is None for match in matches):
        return False, each_claim, None
    rows = [match.groups() for match in matches]
    compact = [m for line in text.splitlines() if (m := _COMPACT_TARGETS.fullmatch(line))]
    if compact:
        if rows or len(compact) != 1 or not each_claim or _TARGET_SHARE.fullmatch(compact[0][2]) is None:
            return False, each_claim, None
        # Compare this literal list in written order; we do not emit synthetic TP indexes or sort the source.
        rows = [(str(index), value, None, None)
                for index, value in enumerate(re.split(r"[ \t]+[–-][ \t]+", compact[0][1]), 1)]
    targets = reading.get("targets") or []
    if not rows or len(rows) != len(targets):
        return False, each_claim, None
    # Report the written sum even if the reader withheld an invalid allocation.
    source_weights = [Decimal(row[2] or row[3] or each_claim) for row in rows if row[2] or row[3] or each_claim]
    if len(source_weights) == len(rows) and sum(source_weights) != 100:
        return False, each_claim, format(sum(source_weights).normalize(), "f")
    prices, weights = set(), []
    try:
        for index, (row, target) in enumerate(zip(rows, targets), 1):
            marker, raw_price, bracket_pct, bare_pct = row
            raw_pct = bracket_pct or bare_pct
            if int(marker) != index or bool(raw_pct) == bool(each_claim):
                return False, each_claim, None
            source_price = Decimal(raw_price.replace(",", ""))
            source_pct = Decimal(raw_pct or each_claim)
            if (source_price in prices or source_price <= 0 or not 0 < source_pct <= 100
                    or not isinstance(target, dict) or target.get("pct_observed") is not True
                    or Decimal(str(target.get("price"))) != source_price
                    or Decimal(str(target.get("close_percent"))) != source_pct):
                return False, each_claim, None
            prices.add(source_price)
            weights.append(source_pct)
    except (ValueError, InvalidOperation, TypeError):
        return False, each_claim, None
    return sum(weights) == 100, each_claim, None


def single_full_target_share_is_stated(text: str, targets: list) -> bool:
    """Distinguish an explicit single 100% allocation from the identical default value.

    Reuse the structured review binding; do not infer a price or allocation. Require an indexed row
    with its own percentage, not an unrelated 100%, an `each` clause, or conflicting rows.
    """
    text = text or ""
    if len(targets) != 1 or _TARGET_SHARE.search(text):
        return False
    rows = [line for line in text.splitlines() if _TARGET_INDEX.match(line)]
    if len(rows) != 1 or "%" not in rows[0]:
        return False
    verified, _, _ = _verified_target_shares(text, {"targets": [{**targets[0], "pct_observed": True}]})
    return verified


def source_review(record: dict, raw_text: str) -> dict:
    """Only structured context and named hard holds, never canonical execution values."""
    text = raw_text or ""
    clauses = "\n".join(part for line in text.splitlines() for part in _CLAUSE_SPLIT.split(line))
    # Bound the new spelling to ladders, which already hard-hold. Do not use a
    # slash normalization to newly qualify previously blocked executable plans.
    if len(set(_INDEXED.findall(clauses))) > 1:
        text = clauses
    reading = record.get("final_reading") or {}
    issues = []
    entries = []
    seen_indices = set(_INDEXED.findall(text))
    for line in text.splitlines():
        match = _LEG.fullmatch(line)
        if match:
            leg = match.groupdict()
            entries.append({"n": int(leg["leg"]), "price": leg["price"],
                            "weight_pct": leg["weight"], "cmp": bool(leg["cmp"])})
        if len(entries) >= 8:
            break
    if len(seen_indices) > 1 or str(reading.get("entry_kind") or (record.get("ai_candidate") or {}).get("entry_kind") or "").upper() == "LADDER":
        issues.append(("MULTI_ENTRY", "entry"))
    frames = stop_line_close_frames(text)
    direction = str(reading.get("side") or "").upper()
    predicate = None
    if frames:
        framed_lines = "\n".join(line for line in text.splitlines() if stop_line_close_frames(line))
        up, down = bool(_ABOVE.search(framed_lines)), bool(_BELOW.search(framed_lines))
        model_frame = normalize_stop_close(reading.get("stop_close"))
        levels = set(_THRESHOLD.findall(framed_lines))
        differs = False
        if len(frames) == 1 and len(levels) == 1 and up != down:
            level = levels.pop()
            predicate = {"level": level, "operator": "above" if up else "below"}
            try:
                differs = Decimal(str(reading.get("stop_loss"))) != Decimal(level)
            except InvalidOperation:
                differs = True
        if (len(frames) != 1 or len(levels) > 1 or model_frame not in frames or (up and down) or differs
                or (up and direction != "SHORT") or (down and direction != "LONG")):
            issues.append(("STOP_CLOSE_UNRESOLVED", "stop_close"))
    weights_verified, each_claim, share_total = _verified_target_shares(text, reading)
    if not weights_verified:
        issues.append(("SHARES_NOT_CARRIED", "targets"))
    info = {"issues": issues, "entry_legs": entries if len(seen_indices) > 1 else [],
            "stop_close_frames": sorted(frames), "stop_close_predicate": predicate, "target_share_each": each_claim,
            "explicit_target_shares_matched": weights_verified and (each_claim is not None or any(
                "%" in line and _TARGET_INDEX.match(line) for line in text.splitlines())),
            **({"invalid_target_share_total": share_total} if share_total is not None else {})}
    # Display only: this is a label in the source, not the AI field or a market decision.
    leverage = [m[1] for line in text.splitlines() if (m := _LEVERAGE_CLAUSE.fullmatch(line))]
    if len(leverage) == 1 and 1 <= int(leverage[0]) <= 125:
        info["source_leverage"] = leverage[0]
    return info
