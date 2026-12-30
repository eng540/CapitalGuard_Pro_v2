"""Evidence gate for the Stage-1 Core data contract.

Owner decision 2026-12-22 19:52 Aden cancelled local interpreters as reading
decision-makers. Raw-text patterns in this module therefore only flag or
block: they never add a level, weight, or share to the saved contract. A
contract value must already be present in the AI reading (with its evidence
marker) or in a documented human correction carried by that reading. The
gate binds such a reading value to its own target/level and checks it against
the source forms posts actually use (decorated rows, slash clauses,
``Each``/«لكل هدف», compact target lists); a value the reading omitted stays
absent and is named as an issue. A risk percent is never a target share.
Incomplete/conflicting shares or entry weights are money issues only. An
entry-leg blocker (MULTI_ENTRY) comes only from the reading's own contract
-- a declared multi-level plan (entry_kind LADDER / entry_levels) that is
incomplete or geometrically inconsistent; a raw entry-line template never
generates it and never reshapes entry/entry_high into levels (contract
decision 2026-12-29). Template leg evidence the reading does not carry is
a named hold (UNREAD_ENTRY_LEVEL, reviewer HOLD 2026-12-29): it supplies
no level and decides no plan shape, but the record does not progress to
simulation until the analyst confirms the plan. An unread number stays
unread. The same hold logic covers a market the post states but the
reading did not carry (MARKET_NOT_CARRIED, reviewer HOLD 2 2026-12-29):
the template never fills the market, and the assumed-market default --
which governs only a post that does not mention the market -- may not
stand in for a stated one, so no simulation runs on a possibly wrong
series until the analyst confirms the market.
"""
import logging
import re
from decimal import Decimal, InvalidOperation

from capitalguard.application.services.stop_close_evidence import (
    normalize_stop_close, stop_line_close_frames,
)
from capitalguard.domain.data_contract import (
    ShareSource, TargetLevel, EntryLevel, classify_entry_weights, classify_shares,
)
from capitalguard.infrastructure.observability.swallow import log_swallowed as _log_swallowed

log = logging.getLogger(__name__)

_NUMBER = r"(?:\d{1,12}(?:\.\d{1,18})?)"
_PRICE = rf"(?:{_NUMBER}|[0-9]{{1,3}}(?:,[0-9]{{3}}){{1,3}}(?:\.[0-9]{{1,18}})?)(?:(?-i:[kKMB]))?"


def _price_value(raw: str) -> Decimal:
    """A stated price with its EXPLICIT k/M/B suffix expanded (45.5k ->
    45500); a bare price is never rescaled."""
    text = str(raw).strip().replace(",", "")
    mult = {"k": 1000, "K": 1000, "M": 1000000, "B": 1000000000}.get(text[-1:], 1)
    return Decimal(text[:-1] if mult != 1 else text) * mult
_DECOR = r"(?:[^\w\s]+\s*)?"
_LEG = re.compile(
    rf"^\s*{_DECOR}(?:entry|الدخول|دخول)\s*(?P<leg>[1-9][0-9]?)\s*[-:.–]\s*\$?"
    rf"(?P<price>{_PRICE})(?:\s+(?P<cmp>CMP))?\s*"
    rf"(?:\(?\s*(?P<weight>{_NUMBER})\s*%\s*\)?)?\s*$", re.IGNORECASE,
)
_INDEXED = re.compile(rf"^\s*{_DECOR}(?:entry|الدخول|دخول)\s*([1-9][0-9]?)\s*[-:.–]", re.IGNORECASE | re.MULTILINE)
_FIRST_LEG = re.compile(
    rf"^\s*{_DECOR}(?:entry|الدخول|دخول)\s*[-:.–]\s*\$?(?P<price>{_PRICE})\s*\(\s*(?P<weight>{_NUMBER})\s*%\s*\)\s*$",
    re.IGNORECASE,
)
# Compact weighted list: "Entries: 45523 (40%), 44800 (35%), 44200 (25%)" (weights optional per level).
_ENTRIES_LIST = re.compile(
    rf"^\s*{_DECOR}(?:entries|entry levels|الدخول|مستويات الدخول)\s*[:–-]\s*(?P<body>.+)$", re.IGNORECASE)
_ENTRY_ITEM = re.compile(rf"^\s*\$?(?P<price>{_PRICE})(?:\s*\(\s*(?P<weight>{_NUMBER})\s*%\s*\))?\s*$")
# Each-target share, in either order, Arabic or English. A risk percent never matches:
# it carries no each-target marker, and _RISK_PCT clauses are excluded before binding.
_TARGET_SHARE = re.compile(
    rf"(?:(?<![\w.+-])({_NUMBER})\s*%\s*(?:each\b|per\s+target\b|لكل\s+هدف)"
    rf"|(?:each\s+target|per\s+target|لكل\s+هدف|كل\s+هدف)\s*[:–-]?\s*({_NUMBER})\s*%)", re.IGNORECASE)
_TARGET_PREFIX = r"[ \t]*(?:[^\w\s]+[ \t]*)?(?:TP|target|الهدف)[ \t]*([1-9][0-9]?)(?![0-9])"
_TARGET_INDEX = re.compile(r"^" + _TARGET_PREFIX + r"(?=[ \t:.–\-/]|$)", re.IGNORECASE)
_TARGET_ROW = re.compile(
    rf"^{_TARGET_PREFIX}(?:[ \t]+TP\1(?![0-9]))?(?:[ \t]*[:.–\-][ \t]*|[ \t]+)(?:~~|\*\*|`)?\$?({_PRICE})(?:~~|\*\*|`)?"
    # Share evidence forms only (flag/block, never copied in): "(gain%) 📦30%",
    # "(gain%) 30%", "📦30%", "(30%)", bare "30%", and the @N share syntax
    # ("TP1: 49400 @50.0", % optional) this system itself prints.
    rf"(?:[ \t]*(?:/|\||·|[-–])?[ \t]*(?:\((?:{_NUMBER})[ \t]*%\)[ \t]*(?:📦[ \t]*)?({_NUMBER})[ \t]*%"
    rf"|📦[ \t]*({_NUMBER})[ \t]*%|\(({_NUMBER})[ \t]*%\)|(?:الحصة[ \t]*:[ \t]*)?({_NUMBER})[ \t]*%"
    rf"|(?:\((?:{_NUMBER})[ \t]*%\)[ \t]*)?@[ \t]*({_NUMBER})[ \t]*%?))?"
    rf"(?:[ \t]+(?:each|per[ \t]+target|لكل[ \t]+هدف))?[ \t]*$",
    re.IGNORECASE,
)
_COMPACT_TARGETS = re.compile(
    rf"^[ \t]*(?:[^\w\s]+[ \t]*)?(?:targets|أهداف|الأهداف)[ \t]*[:–\-][ \t]*"
    rf"({_PRICE}(?:[ \t]*(?:[–\-/])[ \t]*{_PRICE})+)(?:[ \t]*\(([^()]{{1,40}})\))?[ \t]*$", re.IGNORECASE,
)
_RISK_WORD = re.compile(r"\brisk\b|مخاطر|المخاطرة", re.IGNORECASE)
_PCT_TOKEN = re.compile(rf"(?<![\w.+-])({_NUMBER})\s*%")

_CLAUSE_SPLIT = re.compile(
    r"[ \t]+/[ \t]+(?=(?:entr(?:y|ies)|targets?|tp\d{1,2}|stop(?:[ \t]*loss)?|sl|lev(?:erage)?|"
    r"الدخول|دخول|أهداف|الأهداف|الهدف|وقف|رافعة|الرافعة)(?![\w])|@[A-Za-z0-9_]{1,64}[ \t]*$)",
    re.IGNORECASE,
)
_LEVERAGE_CLAUSE = re.compile(r"^[ \t]*(?:lev(?:erage)?|رافعة|الرافعة)[ \t]*[:–-][ \t]*([1-9][0-9]{0,2})[ \t]*[x×][ \t]*$", re.IGNORECASE)

_BELOW = re.compile(r"\b(?:below|under)\b|تحت|أدنى|أقل", re.IGNORECASE)
_ABOVE = re.compile(r"\b(?:above|over)\b|فوق|أعلى|أكثر", re.IGNORECASE)
_THRESHOLD = re.compile(rf"(?:\b(?:below|under|above|over)\b|تحت|أقل من|فوق|أعلى من)\s+\$?({_PRICE})(?![\d.])", re.IGNORECASE)

# Money-only issues: the price path (lifecycle + hits) always runs; only the
# unsupported money number is blocked. Everything else in `issues` blocks path.
MONEY_ONLY_CODES = frozenset({"SHARES_NOT_CARRIED", "ENTRY_WEIGHTS_UNRESOLVED", "ENTRY_WEIGHTS_INVALID"})


_UNICODE_SPACES = dict.fromkeys(map(ord, "\u00a0\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u202f"), " ")


def _clauses(text: str) -> list[str]:
    """Source clauses: lines, with slash-separated labelled clauses split out.
    A slash inside a pair (BTC/USDT), a stop frame (SL 10 / 1H) or a share
    (TP1 46000 / 50%) is not a clause boundary."""
    out = []
    for line in (text or "").translate(_UNICODE_SPACES).splitlines():
        out.extend(part.strip() for part in _CLAUSE_SPLIT.split(line) if part.strip())
    return out


def _each_claims(text: str) -> list[str]:
    claims = []
    for m in _TARGET_SHARE.finditer(text):
        claims.append(m.group(1) or m.group(2))
    return claims


def _target_share_evidence(text: str, reading: dict) -> dict:
    """Source-share evidence for flagging/blocking and for checking shares the
    reading itself carries. Bound values here are comparison evidence only:
    callers must never copy them into the contract."""
    text = (text or "").translate(dict.fromkeys(map(ord, "\u2066\u2067\u2068\u2069")))
    clauses = _clauses(text)
    targets = reading.get("targets") or []
    each = _each_claims(text)
    each_claim = each[0] if len(each) == 1 else None
    rows: list[tuple[int, Decimal, Decimal | None, str]] = []
    compact_rows: list[tuple[int, Decimal, str]] = []
    compact_each = None
    compact_count = 0
    for clause in clauses:
        if _TARGET_INDEX.match(clause):
            m = _TARGET_ROW.fullmatch(clause)
            if m:
                marker, raw_price, *pct_groups = m.groups()
                raw_pct = next((g for g in pct_groups if g), None)
                # "TP1 46000 risk 2%" — a risk percent is never this target's share.
                if raw_pct and re.search(rf"(?:risk|مخاطر\w*)\s*[:–-]?\s*{re.escape(raw_pct)}\s*%", clause, re.IGNORECASE):
                    raw_pct = None  # a risk percent is never this target's share
                if raw_pct and _TARGET_SHARE.search(clause):
                    raw_pct = None  # "TP2 47300 / 50% each": the each-claim binds, not a per-row share
                # The @N form is an explicit share marker like 📦: a share
                # equal to the price move stays a share (HOLD 19168).
                at_share = bool(pct_groups and pct_groups[-1])
                if raw_pct and "📦" not in clause and not at_share:
                    # A percent equal to the price MOVE from the reading's entry
                    # ("TP2: 0.20000 (50.9%)") states the gain, never the close
                    # share. Deterministic arithmetic on reading values only;
                    # a 📦-marked percent is a share even when it equals the move.
                    try:
                        _entry = Decimal(str(reading.get("entry")))
                        _move = abs(_price_value(raw_price) / _entry - 1) * 100
                        _decimals = len(raw_pct.split(".")[1]) if "." in raw_pct else 0
                        if _entry > 0 and abs(Decimal(raw_pct) - _move) <= max(Decimal("0.05"), Decimal(1).scaleb(-_decimals) / 2):
                            raw_pct = None
                    except Exception as _exc:
                        _log_swallowed(log, "historical_structured_review:move_pct_parse", _exc, level=logging.DEBUG)
                rows.append((int(marker), _price_value(raw_price),
                             Decimal(raw_pct) if raw_pct else None, clause))
            else:
                rows.append((-1, Decimal(0), None, clause))  # indexed row we cannot bind: conflicting, named
        elif (cm := _COMPACT_TARGETS.fullmatch(clause)):
            compact_count += 1
            prices = [p for p in re.split(r"[ \t]*(?:[–\-/])[ \t]*", cm.group(1)) if p]
            compact_rows = [(i, _price_value(p), clause) for i, p in enumerate(prices, 1)]
            if cm.group(2):
                inner = _each_claims(cm.group(2))
                compact_each = inner[0] if len(inner) == 1 else None
                if compact_each is None and _PCT_TOKEN.search(cm.group(2)):
                    compact_each = ""  # a percent we cannot bind as each-share: conflicting
    # A targets clause that does not bind cleanly (e.g. "(50% Each) as an
    # example") must not let the each-claim bind on its own.
    def _bare_targets_heading(c: str) -> bool:
        # "🎯 **TARGETS**" is a heading over per-row targets, not a compact
        # clause that failed to bind (phase-10 live defect: it poisoned every
        # ADNAN row binding into "conflicting").
        return bool(re.fullmatch(r"[ \t]*(?:[^\w\s]+[ \t]*)?(?:targets|أهداف|الأهداف)[ \t]*[:：]?[ \t]*", c.replace("*", ""), re.IGNORECASE))
    malformed_compact = any(re.match(r"^[ \t]*(?:[^\w\s]+[ \t]*)?(?:targets|أهداف|الأهداف)\b", c, re.IGNORECASE)
                            and not _bare_targets_heading(c)
                            and not _COMPACT_TARGETS.fullmatch(c) for c in clauses)
    explicit = bool(rows or compact_rows or each)
    # A bare percent list ("50% / 20% / 30%") states shares without binding them
    # to targets: explicit, unbound, money blocked — never silently dropped.
    unbound_list = []
    if not rows and not compact_rows and not each:
        for clause in clauses:
            if _RISK_WORD.search(clause) or _TARGET_INDEX.match(clause):
                continue
            pcts = _PCT_TOKEN.findall(clause)
            if len(pcts) >= 2 and len(pcts) == len(targets):
                unbound_list = [Decimal(p) for p in pcts]
    bound: list[Decimal | None] = [None] * len(targets)
    evidence: list[str | None] = [None] * len(targets)
    conflicting = False
    if len(each) > 1 or compact_count > 1 or compact_each == "" or malformed_compact:
        conflicting = True
    if rows and compact_rows:
        conflicting = True
    if unbound_list:
        conflicting = True
        bound = list(unbound_list)
        evidence = ["unbound percent list"] * len(targets)
    elif compact_rows:
        if len(compact_rows) != len(targets):
            conflicting = True
        share = Decimal(compact_each or each_claim) if (compact_each or each_claim) else None
        if share is not None and each_claim and compact_each and Decimal(each_claim) != Decimal(compact_each):
            conflicting = True
        seen_prices = set()
        for index, price, clause in compact_rows:
            if price in seen_prices or price <= 0:
                conflicting = True
            seen_prices.add(price)
            if index <= len(targets):
                bound[index - 1] = share
                evidence[index - 1] = clause
                try:
                    if Decimal(str(targets[index - 1].get("price"))) != price:
                        conflicting = True
                except Exception:
                    conflicting = True
    elif rows:
        if len(rows) != len(targets):
            conflicting = True
        seen_idx, seen_prices = set(), set()
        for pos, (marker, price, share, clause) in enumerate(rows, 1):
            if marker < 1 or marker in seen_idx or price in seen_prices or price <= 0:
                conflicting = True
            seen_idx.add(marker); seen_prices.add(price)
            # Written order is the binding: row i binds target i; a marker or
            # price that disagrees with the reading is a conflicting binding.
            idx = pos - 1
            if idx < len(targets):
                if marker != pos:
                    conflicting = True
                try:
                    if Decimal(str(targets[idx].get("price"))) != price:
                        conflicting = True
                except Exception:
                    conflicting = True
                if share is not None and each_claim:
                    conflicting = True  # per-row share plus an each-claim: two bindings
                bound[idx] = share if share is not None else (Decimal(each_claim) if each_claim else None)
                evidence[idx] = clause
    elif each_claim and targets and not malformed_compact:
        bound = [Decimal(each_claim)] * len(targets)
        evidence = [f"{each_claim}% each"] * len(targets)
    # A reading share marked observed that disagrees with the bound evidence is
    # a conflicting binding (money blocked), never silently replaced.
    for bound_share, target in zip(bound, targets):
        if bound_share is not None and isinstance(target, dict) and target.get("pct_observed") is True:
            try:
                if Decimal(str(target.get("close_percent"))) != bound_share:
                    conflicting = True
            except Exception:
                conflicting = True
    total = sum(b for b in bound if b is not None) if any(b is not None for b in bound) else None
    # Target rows without a percent are not share evidence: only a stated
    # percent (row/each/compact/unbound list) can flag an unread share.
    share_explicit = bool(each or unbound_list or compact_each
                          or any(row[2] is not None for row in rows))
    return {"bound": bound, "evidence": evidence, "conflicting": conflicting,
            "explicit": explicit or bool(unbound_list), "share_explicit": share_explicit,
            "each_claim": each_claim, "total": total, "unbound_list": unbound_list}


def _verified_target_shares(text: str, reading: dict) -> tuple[bool, str | None, str | None]:
    """Complete-binding check kept for callers that need exactly that: every
    target bound, prices/markers agreeing, reading carrying the same observed
    shares, sum exactly 100. Partial/over bindings are valid evidence now and
    are classified by the data contract — they are simply not 'complete'."""
    info = _target_share_evidence(text, reading)
    targets = reading.get("targets") or []
    if not info["explicit"] and not any("%" in c for c in _clauses(text)):
        return True, None, None
    total_str = format(info["total"].normalize(), "f") if info["total"] is not None else None
    if info["conflicting"] or any(b is None for b in info["bound"]) or info["total"] != 100:
        return False, info["each_claim"], total_str if info["total"] not in (None, 100) else None
    try:
        for bound_share, target in zip(info["bound"], targets):
            if not isinstance(target, dict) or target.get("pct_observed") is not True \
                    or Decimal(str(target.get("close_percent"))) != bound_share:
                return False, info["each_claim"], None
    except (ValueError, InvalidOperation, TypeError):
        return False, info["each_claim"], None
    return True, info["each_claim"], None


def single_full_target_share_is_stated(text: str, targets: list) -> bool:
    """True only when the reading itself carries the observed 100% share and
    the source evidence agrees. Local evidence never upgrades an omitted or
    unobserved share into the contract."""
    text = text or ""
    if len(targets) != 1 or _TARGET_SHARE.search(text):
        return False
    target = targets[0]
    if not isinstance(target, dict) or target.get("pct_observed") is not True:
        return False
    try:
        if Decimal(str(target.get("close_percent", target.get("pct")))) != 100:
            return False
    except Exception:
        return False
    rows = [c for c in _clauses(text) if _TARGET_INDEX.match(c)]
    if len(rows) != 1 or "%" not in rows[0]:
        return False
    verified, _, _ = _verified_target_shares(text, {"targets": targets})
    return verified


def _resolved_weighted_entry_legs(entries: list, reading: dict) -> list:
    """Stated weighted entry legs (N levels, no count limit) when the source
    resolves them: consecutive numbering from 1, distinct prices stepping
    toward the stop, every weight in (0, 100], total at most 100 (under 100
    is a declared partial allocation, never normalized), the reading's scalar
    entry is leg 1, and every target lies beyond leg 1. Anything else is not
    a weighted plan: no leg is simulated as if it were the whole position."""
    if len(entries) < 2 or [e.get("n") for e in entries] != list(range(1, len(entries) + 1)):
        return []
    try:
        prices = [Decimal(str(e["price"]).replace(",", "")) for e in entries]
        if any(e.get("weight_pct") in (None, "") for e in entries):
            return []
        weights = [Decimal(str(e["weight_pct"])) for e in entries]
        side = str(reading.get("side") or "").upper()
        stop = Decimal(str(reading["stop_loss"])) if reading.get("stop_loss") not in (None, "") else None
        entry = Decimal(str(reading["entry"])) if reading.get("entry") not in (None, "") else None
        targets = [Decimal(str(t["price"])) for t in reading.get("targets") or []
                   if isinstance(t, dict) and t.get("price") not in (None, "")]
    except (InvalidOperation, ValueError, TypeError, KeyError):
        return []
    if (len(set(prices)) != len(prices) or any(p <= 0 for p in prices)
            or any(not 0 < w <= 100 for w in weights) or sum(weights) > 100
            or entry != prices[0] or stop is None or not targets):
        return []
    if side == "LONG" and not (stop < prices[-1] and all(a > b for a, b in zip(prices, prices[1:]))
                               and prices[0] < min(targets)):
        return []
    if side == "SHORT" and not (max(targets) < prices[0]
                                and all(a < b for a, b in zip(prices, prices[1:])) and prices[-1] < stop):
        return []
    if side not in ("LONG", "SHORT"):
        return []
    return [{"price": format(p.normalize(), "f"), "weight_pct": format(w.normalize(), "f")}
            for p, w in zip(prices, weights)]


def _entry_geometry_ok(entries: list, reading: dict) -> bool:
    """Unweighted levels still need sane geometry to run the path per level:
    distinct prices stepping toward the stop, leg 1 is the scalar entry."""
    if len(entries) < 2:
        return True
    try:
        prices = [Decimal(str(e["price"]).replace(",", "")) for e in entries]
        side = str(reading.get("side") or "").upper()
        stop = Decimal(str(reading["stop_loss"])) if reading.get("stop_loss") not in (None, "") else None
        entry = Decimal(str(reading["entry"])) if reading.get("entry") not in (None, "") else None
    except (InvalidOperation, ValueError, TypeError, KeyError):
        return False
    if len(set(prices)) != len(prices) or any(p <= 0 for p in prices) or entry != prices[0] or stop is None:
        return False
    if side == "LONG":
        return stop < prices[-1] and all(a > b for a, b in zip(prices, prices[1:]))
    if side == "SHORT":
        return all(a < b for a, b in zip(prices, prices[1:])) and prices[-1] < stop
    return False


def _entry_leg_evidence(text: str) -> list:
    entries = []
    for clause in _clauses(text):
        match = _LEG.fullmatch(clause)
        if match:
            leg = match.groupdict()
            entries.append({"n": int(leg["leg"]), "price": format(_price_value(leg["price"]).normalize(), "f"),
                            "weight_pct": leg["weight"], "cmp": bool(leg["cmp"]), "evidence": clause})
            continue
        first = _FIRST_LEG.fullmatch(clause)
        if first and not any(e["n"] == 1 for e in entries):
            entries.append({"n": 1, "price": format(_price_value(first.group("price")).normalize(), "f"),
                            "weight_pct": first.group("weight"), "cmp": False, "evidence": clause})
            continue
        lst = _ENTRIES_LIST.fullmatch(clause)
        if lst and not entries:
            items = [part.strip() for part in lst.group("body").split(",") if part.strip()]
            parsed = []
            for i, item in enumerate(items, 1):
                m = _ENTRY_ITEM.fullmatch(item)
                if not m:
                    parsed = []
                    break
                parsed.append({"n": i, "price": format(_price_value(m.group("price")).normalize(), "f"),
                               "weight_pct": m.group("weight"), "cmp": False, "evidence": clause})
            if len(parsed) >= 2:
                entries = parsed
    entries.sort(key=lambda e: e["n"])
    return entries


def _dec_or_none(value) -> Decimal | None:
    if value in (None, ""):
        return None
    try:
        out = Decimal(str(value).replace(",", "").strip())
    except (InvalidOperation, ValueError, TypeError):
        return None
    return out if out.is_finite() else None


def _fmt_dec(value: Decimal | None) -> str | None:
    return None if value is None else format(value.normalize(), "f")


def _values_allowed(record: dict) -> bool:
    """A legacy local-fallback reading is provenance only (19:52 decision):
    its values never enter the contract. AI readings and documented human
    corrections carried in the reading do."""
    return not (record.get("mode") == "LOCAL_FALLBACK"
                or record.get("reading_source") == "local_fallback")


def _reading_entry_levels(record: dict, reading: dict) -> list:
    """Entry levels carried by the reading itself — never by raw-text parsing.

    Shapes: an explicit ``entry_levels``/``entry_terms`` list (AI reading or
    documented correction), or a LADDER reading's entry + entry_high pair
    (weights then stay unknown: the reading carries none)."""
    if not _values_allowed(record):
        return []
    corrected = (record.get("mode") == "CORRECTED_DRAFT"
                 or record.get("reading_source") == "user_corrected")
    raw = reading.get("entry_levels")
    if not isinstance(raw, list) or not raw:
        # Single-Truth saved shape: record.entries / reading.entries carry the
        # AI levels with pct weights; consuming them is not local completion.
        terms = reading.get("entry_terms") or reading.get("entries") or record.get("entries")
        raw = terms if isinstance(terms, list) and terms and all(
            isinstance(t, dict) and t.get("price_to") in (None, "") for t in terms) else None
    levels = []
    if raw:
        for i, leg in enumerate(raw, 1):
            if not isinstance(leg, dict):
                continue
            price = _dec_or_none(leg.get("price"))
            weight = _dec_or_none(leg.get("weight_pct", leg.get("weight", leg.get("pct"))))
            source = (ShareSource.USER_CORRECTED
                      if corrected or leg.get("weight_source") == "USER_CORRECTED"
                      else ShareSource.STATED if weight is not None else ShareSource.UNKNOWN)
            try:
                n = int(leg.get("n") or i)
            except (TypeError, ValueError):
                n = i
            levels.append({"n": n, "price": _fmt_dec(price), "weight_pct": _fmt_dec(weight),
                           "weight_source": source})
        levels.sort(key=lambda e: e["n"])
        return levels
    if str(reading.get("entry_kind") or "").upper() == "LADDER":
        entry, high = _dec_or_none(reading.get("entry")), _dec_or_none(reading.get("entry_high"))
        if entry is not None and high is not None and entry != high:
            return [{"n": 1, "price": _fmt_dec(entry), "weight_pct": None,
                     "weight_source": ShareSource.UNKNOWN},
                    {"n": 2, "price": _fmt_dec(high), "weight_pct": None,
                     "weight_source": ShareSource.UNKNOWN}]
    return []


def source_review(record: dict, raw_text: str) -> dict:
    """Evidence flags + the Stage-1 data contract for one reading.

    Contract values come only from the reading; raw text only flags/blocks.
    `issues` keeps every named issue for display; `path_issues` are the only
    ones that may stop simulation, `money_issues` block only the money number.
    """
    text = raw_text or ""
    reading = record.get("final_reading") or {}
    issues: list = []
    # --- entry levels: reading-carried values, raw legs as evidence only ---
    evidence_entries = _entry_leg_evidence(text)
    reading_levels = _reading_entry_levels(record, reading)
    # No reshaping: entry + entry_high stay exactly what the reading declares
    # (a zone, or a LADDER pair via _reading_entry_levels). An entry-line
    # template matching those prices never reclassifies the plan shape.
    reading_prices = [_dec_or_none(e["price"]) for e in reading_levels]
    evidence_prices = [_dec_or_none(e["price"]) for e in evidence_entries]
    ladder_claimed = str(reading.get("entry_kind") or
                         (record.get("ai_candidate") or {}).get("entry_kind") or "").upper() == "LADDER"
    # Template leg evidence the reading does not carry: a named hold, never
    # a supplied level. Carried prices include the scalar entry/entry_high
    # (a zone carrying both bounds is complete, not unread); only an
    # evidence price absent from every carried form is unread.
    carried_prices = [p for p in reading_prices if p is not None]
    for _key in ("entry", "entry_high"):
        _scalar = _dec_or_none(reading.get(_key))
        if _scalar is not None and _scalar not in carried_prices:
            carried_prices.append(_scalar)
    unread_entry_prices = [price for price in evidence_prices
                           if price is not None and price not in carried_prices]
    entry_evidence_unread = bool(len(evidence_entries) > 1 and unread_entry_prices)
    # Weight evidence checks the reading's own weights; it never supplies one.
    weight_conflict_ns = set()
    weight_evidence_unread = False
    for ev in evidence_entries:
        ev_price, ev_weight = _dec_or_none(ev["price"]), _dec_or_none(ev.get("weight_pct"))
        if ev_weight is None:
            continue
        match = next((e for e in reading_levels if _dec_or_none(e["price"]) == ev_price), None)
        if match is None:
            continue  # already an unread-level path block
        if match["weight_pct"] is None:
            weight_evidence_unread = True
        elif _dec_or_none(match["weight_pct"]) != ev_weight:
            weight_conflict_ns.add(match["n"])
    entry_axis = classify_entry_weights([
        EntryLevel(e["n"], _dec_or_none(e["price"]), _dec_or_none(e["weight_pct"]),
                   ShareSource.CONFLICTING if e["n"] in weight_conflict_ns else e["weight_source"],
                   next((ev["evidence"] for ev in evidence_entries
                         if _dec_or_none(ev["price"]) == _dec_or_none(e["price"])
                         and _dec_or_none(ev.get("weight_pct")) == _dec_or_none(e["weight_pct"])), None))
        for e in reading_levels]) if len(reading_levels) > 1 else None
    geometry_ok = _entry_geometry_ok(reading_levels, reading) if len(reading_levels) > 1 else True
    weighted_levels = _resolved_weighted_entry_legs(reading_levels, reading) \
        if len(reading_levels) > 1 and geometry_ok and not weight_conflict_ns else []
    if ladder_claimed and len(reading_levels) <= 1:
        # The reading's own contract declares a multi-level plan but does not
        # carry its levels: simulating the scalar entry alone would
        # misrepresent the plan the AI itself declared.
        issues.append(("MULTI_ENTRY", "entry"))
    elif len(reading_levels) > 1 and not geometry_ok:
        issues.append(("MULTI_ENTRY", "entry"))  # reading levels conflict geometrically with entry/stop
    elif len(reading_levels) > 1 and not weighted_levels:
        if entry_axis and entry_axis["status"] in {"OVER_100", "CONFLICTING"}:
            issues.append(("ENTRY_WEIGHTS_INVALID", "entry"))
        elif entry_axis and entry_axis["status"] in {"COMPLETE", "PARTIAL_DECLARED"}:
            issues.append(("MULTI_ENTRY", "entry"))  # weights fine but plan geometry (targets/stop) conflicts
        else:
            # No/partial reading weights: path runs per level, aggregate return unresolved.
            issues.append(("ENTRY_WEIGHTS_UNRESOLVED", "entry"))
    if weight_evidence_unread and len(reading_levels) > 1 \
            and ("ENTRY_WEIGHTS_UNRESOLVED", "entry") not in issues \
            and ("MULTI_ENTRY", "entry") not in issues:
        issues.append(("ENTRY_WEIGHTS_UNRESOLVED", "entry"))
    if entry_evidence_unread and ("MULTI_ENTRY", "entry") not in issues:
        # Named hold at the record boundary (reviewer HOLD 2026-12-29): the
        # post states more than one entry level and the reading carries only
        # some of them, so simulating the carried entry alone would silently
        # drop a stated level. Evidence only -- no level/weight is supplied
        # and the plan shape is not decided here; the analyst's documented
        # confirmation (correction path) is what releases the hold. A path
        # issue, not money-only and not provisional: needs_review holds.
        issues.append(("UNREAD_ENTRY_LEVEL", "entry"))
    # Stated market the reading did not carry: a named hold, never a filled
    # value (reviewer HOLD 2 2026-12-29). The market-word template is
    # evidence only -- it does not decide the market -- but a post that
    # states SPOT (or FUTURES, or both) whose reading carries no market may
    # not progress on the assumed-market default or a leverage inference:
    # that default governs only a post that does not mention the market.
    # A path issue, not money-only and not provisional; the analyst's
    # documented confirmation of the market releases it.
    from capitalguard.application.services.historical_ai_first_adapter import (
        market_statement as _market_statement, reading_market as _reading_market)
    stated_market_not_carried = _market_statement(text) \
        if _reading_market(reading) is None else None
    if stated_market_not_carried:
        issues.append(("MARKET_NOT_CARRIED", "market"))
    # Levels pass to the saved contract only as the reading carries them, and
    # only with sane geometry; a blocked plan passes none.
    contract_levels = ([{"price": e["price"], "weight_pct": e["weight_pct"]} for e in reading_levels]
                       if len(reading_levels) > 1 and geometry_ok else [])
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
            level = format(_price_value(levels.pop()).normalize(), "f")
            predicate = {"level": level, "operator": "above" if up else "below"}
            try:
                differs = Decimal(str(reading.get("stop_loss"))) != Decimal(level)
            except InvalidOperation:
                differs = True
        if len(frames) >= 1 and model_frame is not None and model_frame not in frames:
            # Differing frame is a named conflict; neither frame is deleted.
            issues.append(("STOP_CLOSE_FRAME_CONFLICT", "stop_close"))
        elif (len(frames) != 1 or len(levels) > 1 or model_frame not in frames or (up and down) or differs
                or (up and direction != "SHORT") or (down and direction != "LONG")):
            issues.append(("STOP_CLOSE_UNRESOLVED", "stop_close"))
    # --- target shares: reading-carried values, raw shares as evidence only ---
    bound_info = _target_share_evidence(text, reading)
    targets = reading.get("targets") or []
    provenance = record.get("allocation_provenance") or []
    corrected = (record.get("mode") == "CORRECTED_DRAFT"
                 or record.get("reading_source") == "user_corrected")
    target_levels = []
    ai_shares: list = []
    share_evidence_unread = False
    for i, t in enumerate(targets, 1):
        share = None
        source = ShareSource.UNKNOWN
        if _values_allowed(record) and isinstance(t, dict):
            value = _dec_or_none(t.get("close_percent", t.get("pct")))
            observed = (t.get("pct_observed") is True
                        or (i - 1 < len(provenance)
                            and provenance[i - 1] in {"SOURCE_MARKER", "SOURCE_BARE_TOKEN"}))
            if value is not None and (corrected or t.get("share_source") == "USER_CORRECTED"):
                share, source = value, ShareSource.USER_CORRECTED
            elif value is not None and observed:
                share, source = value, ShareSource.STATED
        ai_shares.append(share)
        bound_share = bound_info["bound"][i - 1] if i - 1 < len(bound_info["bound"]) else None
        if bound_info["share_explicit"] and share is None:
            share_evidence_unread = True  # stated in source, absent from reading: flag only, stays None
        evidence_clause = None
        if share is not None and (bound_info["share_explicit"] or bound_info["conflicting"]):
            if bound_info["conflicting"] or (bound_info["share_explicit"]
                                            and (bound_share is None or bound_share != share)):
                source = ShareSource.CONFLICTING  # reading value kept, money blocked, never replaced
            else:
                evidence_clause = bound_info["evidence"][i - 1] \
                    if i - 1 < len(bound_info["evidence"]) else None
        price = _dec_or_none(t.get("price")) if isinstance(t, dict) else _dec_or_none(t)
        target_levels.append(TargetLevel(i, price, share, source, evidence_clause))
    shares_axis = classify_shares(target_levels)
    if share_evidence_unread or bound_info["conflicting"] and any(s is not None for s in ai_shares):
        issues.append(("SHARES_NOT_CARRIED", "targets"))
    elif shares_axis["money_blocked"] and shares_axis["status"] != "UNKNOWN":
        issues.append(("SHARES_NOT_CARRIED", "targets"))
    elif bound_info["conflicting"] and bound_info["share_explicit"] and len(targets) > 1:
        issues.append(("SHARES_NOT_CARRIED", "targets"))
    path_issues = [i for i in issues if i[0] not in MONEY_ONLY_CODES]
    money_issues = [i for i in issues if i[0] in MONEY_ONLY_CODES]
    ai_total = sum(s for s in ai_shares if s is not None) if any(s is not None for s in ai_shares) else None
    each_claim = bound_info["each_claim"]
    target_share_each = (format(ai_shares[0].normalize(), "f")
                         if ai_shares and all(s is not None and s == ai_shares[0] for s in ai_shares)
                         and each_claim is not None and _dec_or_none(each_claim) == ai_shares[0]
                         and not bound_info["conflicting"] else None)
    info = {"issues": issues, "path_issues": path_issues, "money_issues": money_issues,
            "entry_legs": [],  # raw legs are evidence only; their values never enter the contract
            "entry_evidence_unread": entry_evidence_unread,
            "unread_entry_prices": [_fmt_dec(p) for p in unread_entry_prices],
            # Evidence name only (SPOT/FUTURES/BOTH as stated); never a
            # market value for the contract.
            "stated_market_not_carried": stated_market_not_carried,
            "share_evidence_unread": share_evidence_unread,
            "entry_levels": weighted_levels,
            "entry_levels_all": contract_levels,
            # Evidence-vs-reading weight conflict: travels with the saved
            # levels so measurement blocks official PnL/R (activations stay).
            "entry_weights_conflicting": bool(weight_conflict_ns),
            "stop_close_frames": sorted(frames), "stop_close_predicate": predicate,
            # Evidence is built only from the AI reading's own stop_close;
            # a frame found only in raw text marks/blocks via
            # stop_close_frames + issues, it never fills the absent value.
            "stop_close_evidence": (
                __import__("capitalguard.application.services.stop_close_evidence", fromlist=["stop_close_evidence"]).stop_close_evidence(
                    normalize_stop_close(reading.get("stop_close")),
                    direction, reading.get("stop_loss"))
                if normalize_stop_close(reading.get("stop_close")) else None),
            # Stage-1 corrected decision preserved: local evidence only
            # marks/blocks; target_share_each is carried only when the AI
            # shares themselves match the each-claim, never filled from raw.
            "target_share_each": target_share_each,
            "explicit_target_shares_matched": bool(
                bound_info["share_explicit"] and not bound_info["conflicting"]
                and len(ai_shares) == len(targets) and ai_shares
                and all(s is not None for s in ai_shares)
                and list(bound_info["bound"]) == ai_shares),
            "data_contract": {"shares": shares_axis, "entry_weights": entry_axis},
            **({"invalid_target_share_total": format(ai_total.normalize(), "f")}
               if ai_total is not None and ai_total != 100
               and ("SHARES_NOT_CARRIED", "targets") in issues else {})}
    leverage = [m[1] for line in _clauses(text) if (m := _LEVERAGE_CLAUSE.fullmatch(line))]
    if len(leverage) == 1 and 1 <= int(leverage[0]) <= 125:
        info["source_leverage"] = leverage[0]
    return info
