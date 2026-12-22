"""Source-evidence binding for the Stage-1 Core data contract.

This is the one evidence gate every reader (AI, declared local fallback, user
correction) passes through: it binds each stated share to its own target and
each stated weight to its own entry level from the source text, in the forms
posts actually use (decorated rows, slash clauses, ``Each``/«لكل هدف», compact
target lists). A risk percent is never a target share. It never chooses a
price, market, or stop model, and it never invents a value: an unbound share
stays None. Incomplete/conflicting shares or entry weights are money issues
only — they never block the price path (owner decisions 2026-12-22).
"""
import re
from decimal import Decimal, InvalidOperation

from capitalguard.application.services.stop_close_evidence import (
    normalize_stop_close, stop_line_close_frames,
)
from capitalguard.domain.data_contract import (
    ShareSource, TargetLevel, EntryLevel, classify_entry_weights, classify_shares,
)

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
    rf"^{_TARGET_PREFIX}(?:[ \t]+TP\1(?![0-9]))?(?:[ \t]*[:.–\-][ \t]*|[ \t]+)\$?({_PRICE})"
    rf"(?:[ \t]*(?:/|\||·|[-–])?[ \t]*(?:\(({_NUMBER})[ \t]*%\)|(?:الحصة[ \t]*:[ \t]*)?({_NUMBER})[ \t]*%))?"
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


def _clauses(text: str) -> list[str]:
    """Source clauses: lines, with slash-separated labelled clauses split out.
    A slash inside a pair (BTC/USDT), a stop frame (SL 10 / 1H) or a share
    (TP1 46000 / 50%) is not a clause boundary."""
    out = []
    for line in (text or "").splitlines():
        out.extend(part.strip() for part in _CLAUSE_SPLIT.split(line) if part.strip())
    return out


def _each_claims(text: str) -> list[str]:
    claims = []
    for m in _TARGET_SHARE.finditer(text):
        claims.append(m.group(1) or m.group(2))
    return claims


def bound_target_shares(text: str, reading: dict) -> dict:
    """Bind stated shares to targets from source evidence.

    Returns bound shares (Decimal|None per reading target, in written order),
    evidence clauses, and whether the binding is conflicting. Sum semantics
    (complete/partial/over) are classified by the data contract, not here:
    a stated 80% binds exactly as written and is never normalized.
    """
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
                marker, raw_price, bracket_pct, bare_pct = m.groups()
                raw_pct = bracket_pct or bare_pct
                # "TP1 46000 risk 2%" — a risk percent is never this target's share.
                if raw_pct and re.search(rf"(?:risk|مخاطر\w*)\s*[:–-]?\s*{re.escape(raw_pct)}\s*%", clause, re.IGNORECASE):
                    raw_pct = None  # a risk percent is never this target's share
                if raw_pct and _TARGET_SHARE.search(clause):
                    raw_pct = None  # "TP2 47300 / 50% each": the each-claim binds, not a per-row share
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
    malformed_compact = any(re.match(r"^[ \t]*(?:[^\w\s]+[ \t]*)?(?:targets|أهداف|الأهداف)\b", c, re.IGNORECASE)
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
    return {"bound": bound, "evidence": evidence, "conflicting": conflicting,
            "explicit": explicit or bool(unbound_list), "each_claim": each_claim,
            "total": total, "unbound_list": unbound_list}


def _verified_target_shares(text: str, reading: dict) -> tuple[bool, str | None, str | None]:
    """Complete-binding check kept for callers that need exactly that: every
    target bound, prices/markers agreeing, reading carrying the same observed
    shares, sum exactly 100. Partial/over bindings are valid evidence now and
    are classified by the data contract — they are simply not 'complete'."""
    info = bound_target_shares(text, reading)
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
    text = text or ""
    if len(targets) != 1 or _TARGET_SHARE.search(text):
        return False
    rows = [c for c in _clauses(text) if _TARGET_INDEX.match(c)]
    if len(rows) != 1 or "%" not in rows[0]:
        return False
    verified, _, _ = _verified_target_shares(text, {"targets": [{**targets[0], "pct_observed": True}]})
    return verified


def resolved_weighted_entry_legs(entries: list, reading: dict) -> list:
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


def parse_entry_legs(text: str) -> list:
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


def source_review(record: dict, raw_text: str) -> dict:
    """Structured evidence + the Stage-1 data contract for one reading.

    `issues` keeps every named issue for display; `path_issues` are the only
    ones that may stop simulation, `money_issues` block only the money number.
    """
    text = raw_text or ""
    reading = record.get("final_reading") or {}
    issues: list = []
    entries = parse_entry_legs(text)
    entry_levels = resolved_weighted_entry_legs(entries, reading)
    multi_entry = len(entries) > 1 or str(
        reading.get("entry_kind") or (record.get("ai_candidate") or {}).get("entry_kind") or "").upper() == "LADDER"
    entry_axis = classify_entry_weights([
        EntryLevel(e["n"], Decimal(e["price"]),
                   Decimal(e["weight_pct"]) if e.get("weight_pct") not in (None, "") else None,
                   ShareSource.STATED if e.get("weight_pct") not in (None, "") else ShareSource.UNKNOWN,
                   e.get("evidence")) for e in entries]) if entries else None
    if multi_entry and len(entries) > 1 and not entry_levels:
        if not _entry_geometry_ok(entries, reading):
            issues.append(("MULTI_ENTRY", "entry"))  # geometry conflicts: scalar path would misrepresent the plan
        elif entry_axis and entry_axis["status"] in {"OVER_100", "CONFLICTING"}:
            issues.append(("ENTRY_WEIGHTS_INVALID", "entry"))
        elif entry_axis and entry_axis["status"] in {"COMPLETE", "PARTIAL_DECLARED"}:
            issues.append(("MULTI_ENTRY", "entry"))  # weights fine but plan geometry (targets/stop) conflicts
        else:
            # No/partial weights: path runs per level, aggregate return unresolved.
            issues.append(("ENTRY_WEIGHTS_UNRESOLVED", "entry"))
    elif multi_entry and len(entries) <= 1:
        issues.append(("MULTI_ENTRY", "entry"))  # ladder claimed but levels not in evidence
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
    bound_info = bound_target_shares(text, reading)
    targets = reading.get("targets") or []
    target_levels = []
    for i, t in enumerate(targets, 1):
        share = bound_info["bound"][i - 1] if i - 1 < len(bound_info["bound"]) else None
        if share is None and isinstance(t, dict) and t.get("pct_observed") is True and not bound_info["explicit"]:
            try:
                share = Decimal(str(t.get("close_percent")))
            except Exception:
                share = None
        source = (ShareSource.CONFLICTING if bound_info["conflicting"] and share is not None
                  else ShareSource.STATED if share is not None else ShareSource.UNKNOWN)
        price = None
        try:
            price = Decimal(str(t.get("price"))) if isinstance(t, dict) else Decimal(str(t))
        except Exception:
            price = None
        target_levels.append(TargetLevel(i, price, share, source,
                                         bound_info["evidence"][i - 1] if i - 1 < len(bound_info["evidence"]) else None))
    shares_axis = classify_shares(target_levels)
    if shares_axis["money_blocked"] and shares_axis["status"] != "UNKNOWN":
        issues.append(("SHARES_NOT_CARRIED", "targets"))
    elif bound_info["conflicting"]:
        issues.append(("SHARES_NOT_CARRIED", "targets"))
    path_issues = [i for i in issues if i[0] not in MONEY_ONLY_CODES]
    money_issues = [i for i in issues if i[0] in MONEY_ONLY_CODES]
    info = {"issues": issues, "path_issues": path_issues, "money_issues": money_issues,
            "entry_legs": [{k: v for k, v in e.items() if k != "evidence"} for e in entries] if len(entries) > 1 else [],
            "entry_levels": entry_levels,
            "entry_levels_all": [{"price": e["price"], "weight_pct": e.get("weight_pct")} for e in entries],
            "stop_close_frames": sorted(frames), "stop_close_predicate": predicate,
            "stop_close_evidence": (
                __import__("capitalguard.application.services.stop_close_evidence", fromlist=["stop_close_evidence"]).stop_close_evidence(
                    normalize_stop_close(reading.get("stop_close")) or (sorted(frames)[0] if len(frames) == 1 else None),
                    direction, (predicate or {}).get("level") or reading.get("stop_loss"))
                if frames or reading.get("stop_close") else None),
            "target_share_each": bound_info["each_claim"],
            "explicit_target_shares_matched": bool(bound_info["explicit"] and not bound_info["conflicting"]
                                                   and all(b is not None for b in bound_info["bound"])
                                                   and len(bound_info["bound"]) == len(targets)),
            "data_contract": {"shares": shares_axis, "entry_weights": entry_axis},
            **({"invalid_target_share_total": format(bound_info["total"].normalize(), "f")}
               if bound_info["total"] is not None and bound_info["total"] != 100 else {})}
    leverage = [m[1] for line in _clauses(text) if (m := _LEVERAGE_CLAUSE.fullmatch(line))]
    if len(leverage) == 1 and 1 <= int(leverage[0]) <= 125:
        info["source_leverage"] = leverage[0]
    return info
