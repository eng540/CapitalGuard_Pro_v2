# src/capitalguard/interfaces/telegram/parsers.py
"""
Robust and production-ready text parsers (v1.7.0 - Zero Fix).
✅ HOTFIX: Modified parse_number to correctly accept '0' as a valid number.
This fixes the bug where parse_targets_list would fail if no explicit
percentages (which default to 0) were provided.
"""

import re
import logging
from math import isfinite
from typing import Dict, Any, List, Optional, Union
from decimal import Decimal, InvalidOperation

log = logging.getLogger(__name__)

from capitalguard.domain.value_objects import SHARE_PRECISION_REFUSAL_AR, share_precision_is_storable

# --- Constants and Normalization ---
_AR_TO_EN_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")
_SUFFIXES = {"K": Decimal("1000"), "M": Decimal("1000000"), "B": Decimal("1000000000")}

def _normalize_text(s: str) -> str:
    """Normalizes Arabic numerals and symbols to their English counterparts."""
    if not s:
        return ""
    s = s.translate(_AR_TO_EN_DIGITS)
    s = s.replace("،", ",").replace("؛", ";").replace("؟", "?")
    s = re.sub(r'\s+', ' ', s.strip())
    return s

# --- Core Parsers ---

def parse_number(token: str) -> Optional[Decimal]:
    """
    Parses a single numeric token into a Decimal, supporting suffixes like K, M, B.
    ✅ HOTFIX v1.7.0: Now allows zero (for close_percent=0).
    """
    if token is None:
        return None
        
    try:
        t = _normalize_text(token).upper()
        multiplier = Decimal("1")
        num_part = t

        if t.endswith(tuple(_SUFFIXES.keys())):
            multiplier = _SUFFIXES[t[-1]]
            num_part = t[:-1]

        # A comma is thousands grouping only in strict groups of three
        # ("47,000"); "0,47" is ambiguous and refused, never read as 47.
        from capitalguard.domain.value_objects import parse_grouped_decimal
        result = parse_grouped_decimal(num_part) * multiplier
        
        # ✅ THE FIX: Allow positive numbers or exactly zero (for percentages)
        return result if result.is_finite() and result >= 0 else None
        
    except (InvalidOperation, TypeError, ValueError) as e:
        log.debug("Failed to parse number (%s)", type(e).__name__)
        return None

def parse_targets_list(tokens: List[str], *, strict: bool = False, bare_unstated: bool = False) -> List[Dict[str, Any]]:
    """
    Parses a list of target tokens, e.g., ['60000@50', '62000'].
    A bare target beside a written share keeps its share unstated (None,
    the D contract) — never a written 0 and never a filled remainder.
    Only an all-bare list keeps the established convention (last target
    closes 100%), unless bare_unstated is set (the /log contract, unified
    with /newrec): then every bare share stays unstated (None) and the
    caller asks the analyst's explicit choice — never a silent 0/100. A written share is validated on its literal Decimal
    before any float conversion: finer than the stored 0.01% precision
    is refused explicitly, never rounded by float collapse.
    In strict mode an invalid submitted row must be corrected, never dropped or reallocated.
    """
    parsed_targets = []
    explicit_share = False
    if not tokens:
        return parsed_targets

    for index, token in enumerate(tokens, 1):
        if not token or not token.strip():
            continue
        try:
            price_str, close_pct_str = token, None
            if '@' in token:
                explicit_share = True
                parts = token.split('@', 1)
                price_str, close_pct_str = parts[0].strip(), parts[1].strip().replace('%','')
                if strict and not close_pct_str:
                    raise ValueError('missing target percentage')
            price = parse_number(price_str)
            if close_pct_str is None or close_pct_str in ('-', '—'):
                close_pct = None  # bare / deliberate "@-": unstated, not zero
            elif not close_pct_str:
                close_pct = 0.0  # typed "@" with nothing: protected written zero
            else:
                literal = parse_number(close_pct_str)
                if literal is not None and not share_precision_is_storable(literal):
                    raise ValueError(SHARE_PRECISION_REFUSAL_AR)
                if literal is None:
                    raise ValueError('invalid target percentage')
                close_pct = float(literal)
            if strict and (price is None or price <= 0 or (close_pct is not None and not 0 <= close_pct <= 100)):
                raise ValueError('invalid target price or percentage')
            if price is not None and price > 0 and (close_pct is None or 0 <= close_pct <= 100):
                parsed_targets.append({"price": price, "close_percent": close_pct})
            elif price is None or price <= 0:
                log.warning("Ignoring invalid target price")
        except ValueError as e:
            if str(e) == SHARE_PRECISION_REFUSAL_AR:
                raise
            if strict:
                raise ValueError(f"Target {index} must have a positive price and a valid percentage.") from None
            log.warning("Failed to parse target token (%s)", type(e).__name__)
            continue
        except Exception as e:
            if strict:
                raise ValueError(f"Target {index} must have a positive price and a valid percentage.") from None
            log.warning("Failed to parse target token (%s)", type(e).__name__)
            continue

    if parsed_targets and not explicit_share and not bare_unstated:
        for target in parsed_targets:
            target["close_percent"] = 0.0
        parsed_targets[-1]["close_percent"] = 100.0
    elif not strict and parsed_targets and parsed_targets[-1]["close_percent"] == 0.0 and all(
            t["close_percent"] in (0.0, None) for t in parsed_targets):
        # Established non-Web all-zero convention: last written zero closes.
        parsed_targets[-1]["close_percent"] = 100.0
    elif strict and parsed_targets and all(
            t["close_percent"] in (0.0, None) for t in parsed_targets) and any(
            t["close_percent"] == 0.0 for t in parsed_targets):
        raise ValueError("Explicit target percentages require at least one positive share.")

    return parsed_targets

def targets_from_structured(raw_targets: Any) -> List[Dict[str, Any]]:
    """
    F-71: rebuild target dicts from stored structured values (a list of
    {"price": ..., "close_percent": ...} mappings) without a string round-trip.
    The old "price@close_percent" re-serialization turned a stored None percent
    into the text "None" and parse_targets_list then dropped that target.
    A stored None beside explicit shares stays unstated (None, distinct
    from a written 0); an invalid percent defaults to 0.0; when no
    target carries a positive share the established parse_targets_list
    convention (last target closes 100%) applies.
    """
    parsed_targets: List[Dict[str, Any]] = []
    if not raw_targets or isinstance(raw_targets, (str, bytes)):
        return parsed_targets

    for item in raw_targets:
        if not isinstance(item, dict):
            continue
        try:
            price = parse_number(item.get("price"))
            if price is None or price <= 0:
                log.warning("Ignoring invalid target price")
                continue
            pct_raw = item.get("close_percent")
            if pct_raw is None:
                close_pct = None  # unstated stays unstated (D), never written 0
            else:
                try:
                    literal = pct_raw if isinstance(pct_raw, Decimal) else Decimal(str(pct_raw))
                except (InvalidOperation, TypeError, ValueError):
                    literal = None
                if literal is None or not literal.is_finite() or literal < 0 or literal > 100:
                    close_pct = 0.0
                elif share_precision_is_storable(literal):
                    close_pct = float(literal)
                else:
                    close_pct = literal  # legacy finer share: literal preserved, no float collapse
            parsed_targets.append({"price": price, "close_percent": close_pct})
        except Exception as e:
            log.warning("Failed to restore target (%s)", type(e).__name__)
            continue

    if parsed_targets and all(t["close_percent"] == 0.0 for t in parsed_targets):
        parsed_targets[-1]["close_percent"] = 100.0

    return parsed_targets


def parse_trailing_distance(input_str: str) -> Optional[Dict[str, Union[str, Decimal]]]:
    """
    Parses a trailing stop distance string like "2%" or "500".
    """
    normalized = _normalize_text(input_str).strip().upper()
    if not normalized:
        return None

    if normalized.endswith('%'):
        try:
            value = Decimal(normalized[:-1])
            if 0 < value < 100:
                return {"type": "percentage", "value": value}
        except (InvalidOperation, TypeError, ValueError):
            return None
    else:
        try:
            value = Decimal(normalized)
            if value > 0:
                return {"type": "price_distance", "value": value}
        except (InvalidOperation, TypeError, ValueError):
            return None
    
    return None

_LEV_LABELS = {"lev", "leverage", "رافعة", "الرافعة"}
_LEV_LABELED_VALUE = re.compile(r"^(?:lev(?:erage)?|رافعة|الرافعة)[:=]?(\d{1,4})[xX×]?$", re.IGNORECASE)
_LEV_LABELED_ANY = re.compile(r"^(?:lev(?:erage)?|رافعة|الرافعة)[:=](.*)$", re.IGNORECASE)
_LEV_BARE = re.compile(r"^(\d{1,4}(?:\.\d+)?)[xX×]$", re.IGNORECASE)
_LEV_BARE_X_FIRST = re.compile(r"^[xX×](\d{1,4}(?:\.\d+)?)$", re.IGNORECASE)
_LEV_TRAILING_X = re.compile(r"^\d+(?:\.\d+)?$")
# digits and x/× mixed but in no accepted form ("2x0", "20xx", "xx20", "x2x", "20x9"):
# leverage-shaped yet malformed — refused as unclear, never a price target
_LEV_MALFORMED = re.compile(r"^(?=.*[xX×])(?=.*\d)[\dxX×.]+$")

def _pop_leverage_tokens(tokens: List[str]) -> tuple:
    """Peel one optional trailing leverage marker off a quick-command token list.

    Accepted forms: `20x`, `x20`, `20 x`, `×20`, `lev:20`, `lev 20` (and the Arabic labels رافعة/الرافعة).
    Returns (remaining_tokens, leverage_int_or_None, marker_seen). A marker-shaped token whose
    value fails strict_leverage (integer 1..125, no fractional) sets marker_seen so the caller
    rejects the whole command instead of guessing: an unclear leverage is refused, never adjusted
    or dropped. Fractional forms ("20.9x", "x20.9", "20.9 x", "lev:20.9") pop as markers and are
    refused — never truncated, never falling through to be dropped as an invalid target.
    """
    from capitalguard.interfaces.telegram.leverage_text import strict_leverage
    tokens = list(tokens)
    marker_seen = False
    raw_value = None
    if tokens:
        m = _LEV_LABELED_VALUE.match(tokens[-1]) or _LEV_BARE.match(tokens[-1]) or _LEV_BARE_X_FIRST.match(tokens[-1])
        if m:
            marker_seen = True
            raw_value = m.group(1)
            tokens.pop()
        else:
            labeled = _LEV_LABELED_ANY.match(tokens[-1])
            if labeled:
                # labeled but not a clean number ("lev:abc"): still a marker, refused below
                marker_seen = True
                raw_value = labeled.group(1)
                tokens.pop()
            elif len(tokens) >= 2 and tokens[-2].strip().lower().rstrip(":") in _LEV_LABELS:
                marker_seen = True
                raw_value = tokens.pop()
                tokens.pop()
            elif len(tokens) >= 2 and tokens[-1].lower() in {"x", "×"} and _LEV_TRAILING_X.fullmatch(tokens[-2]):
                # spaced bare form "20 x": never a target, never silently dropped
                marker_seen = True
                raw_value = tokens[-2]
                tokens.pop()
                tokens.pop()
            elif _LEV_MALFORMED.match(tokens[-1]):
                marker_seen = True
                raw_value = None
                tokens.pop()
            elif len(tokens) >= 2 and tokens[-2].lower() in {"x", "×"} and _LEV_TRAILING_X.fullmatch(tokens[-1]):
                # spaced x-first form "x 20": leverage-shaped but ambiguous; refused as unclear,
                # never silently read as a price target with the leverage dropped
                marker_seen = True
                raw_value = None
                tokens.pop()
                tokens.pop()
    if not marker_seen:
        return tokens, None, False
    # strict on every typed surface: a fractional value ("20.9", in any form) is refused, never
    # truncated; the caller then rejects the whole command instead of dropping the marker.
    return tokens, strict_leverage(raw_value), True

def parse_entry_plan_token(value: str) -> Optional[Dict[str, Any]]:
    """One written entry: scalar, zone ``1495..1480`` (one 100% order at the
    first touched edge), or weighted legs ``1495@40+1480@35+1460@10`` (spaces
    also separate legs in the editor form). Shares keep 0.01% precision;
    ``@-`` stays unstated, distinct from a written ``@0``; a total under
    100% leaves a declared unfunded remainder, never normalized."""
    text = _normalize_text(value or "")
    if not text:
        return None
    zone = re.fullmatch(r"([0-9][0-9.]*)\s*(?:\.\.|-)\s*([0-9][0-9.]*)", text)
    if zone:
        first, second = parse_number(zone.group(1)), parse_number(zone.group(2))
        if not first or not second or first == second:
            return None
        return {"entry": first, "entry_kind": "ZONE", "entry_high": str(second),
                "entry_terms": [{"price": first, "price_to": second, "weight": Decimal("100")}]}
    legs = [leg for leg in re.split(r"[+\s]+", text) if leg]
    if len(legs) > 1 or (legs and "@" in legs[0]):
        if not 2 <= len(legs) <= 12:
            return None
        terms = []
        for leg in legs:
            if "@" not in leg:
                return None
            price_str, share_str = leg.split("@", 1)
            price = parse_number(price_str)
            if share_str in ("-", "—"):
                weight = None
            else:
                weight = parse_number(share_str.replace("%", ""))
                if weight is None or not share_precision_is_storable(weight):
                    return None
            if not price:
                return None
            terms.append({"price": price, "weight": weight})
        return {"entry": terms[0]["price"], "entry_kind": "LADDER", "entry_terms": terms}
    entry = parse_number(text)
    return {"entry": entry} if entry else None


def parse_rec_command(text: str, *, targets_bare_unstated: bool = False) -> Optional[Dict[str, Any]]:
    """Parses a quick recommendation command string. An optional trailing leverage marker
    (`20x`, `lev:20`, `رافعة 20`) is accepted after the targets; a marker with an out-of-range
    value rejects the whole command (no guessing)."""
    try:
        normalized_text = _normalize_text(text)
        parts = normalized_text.split()

        if not parts or len(parts) < 5:
            return None

        parts, leverage_x, lev_marker_seen = _pop_leverage_tokens(parts)
        if lev_marker_seen and leverage_x is None:
            return None

        asset = parts[0].upper()
        side = parts[1].upper()
        
        if side not in ["LONG", "SHORT"]:
            return None
            
        plan = parse_entry_plan_token(parts[2])
        entry = plan["entry"] if plan else None
        stop_loss = parse_number(parts[3])
        target_tokens = parts[4:]

        targets = parse_targets_list(target_tokens, bare_unstated=targets_bare_unstated)
        
        # ✅ THE FIX: Check if entry/sl are valid
        if not all([asset, side, entry, stop_loss, targets, entry > 0, stop_loss > 0]):
            return None

        result = {
            "asset": asset, "side": side, "entry": entry,
            "stop_loss": stop_loss, "targets": targets,
            "market": "Futures", "order_type": "LIMIT",
        }
        if leverage_x is not None:
            result["leverage_x"] = leverage_x
        if plan and "entry_terms" in plan:
            result.update({k: plan[k] for k in ("entry_terms", "entry_kind") if k in plan})
            if "entry_high" in plan:
                result["entry_high"] = plan["entry_high"]
        return result
    except (ValueError, IndexError, TypeError) as e:
        log.error("Error parsing rec command (%s)", type(e).__name__)
        return None

def parse_editor_command(text: str, *, targets_bare_unstated: bool = False) -> Optional[Dict[str, Any]]:
    """ParsES a key:value formatted text block."""
    data: Dict[str, Any] = {}
    # The editor's own Arabic example heads its lines with the definite
    # article (الأصل/الاتجاه/الدخول/الأهداف/السوق/الملاحظات); those exact
    # headings must parse, not only the bare nouns.
    key_map = {
        "asset": ["asset", "symbol", "أصل", "الأصل", "رمز", "الرمز"],
        "side": ["side", "type", "اتجاه", "الاتجاه", "نوع", "النوع"],
        "entry": ["entry", "سعر الدخول", "دخول", "الدخول"],
        "stop_loss": ["stop_loss", "stop", "sl", "وقف الخسارة", "وقف", "الوقف"],
        "targets": ["targets", "tps", "أهداف", "اهداف", "الأهداف", "الاهداف"],
        "market": ["market", "سوق", "السوق"],
        "notes": ["notes", "note", "ملاحظات", "الملاحظات", "ملاحظة", "الملاحظة"],
        "leverage_x": ["leverage", "lev", "رافعة", "الرافعة"],
    }
    reverse_key_map = {alias.lower(): key for key, aliases in key_map.items() for alias in aliases}

    for raw_line in text.strip().split("\n"):
        line = _normalize_text(raw_line)
        if ":" not in line:
            continue

        try:
            key_str, value_str = line.split(":", 1)
            key_str, value_str = key_str.strip().lower(), value_str.strip()

            if key_str in reverse_key_map:
                main_key = reverse_key_map[key_str]
                if main_key == "targets":
                    try:
                        data[main_key] = parse_targets_list(value_str.split(), bare_unstated=targets_bare_unstated)
                    except ValueError:
                        return None
                elif main_key == "leverage_x":
                    # The only accepted leverage is the strict integer 1..125 rule (no truncation).
                    # An unclear value is left empty (falsy) here and stays editable in the review card.
                    from capitalguard.interfaces.telegram.leverage_text import strict_leverage
                    data[main_key] = strict_leverage(value_str)
                elif main_key == "entry":
                    plan = parse_entry_plan_token(value_str)
                    if plan:
                        data.update(plan)
                elif main_key == "stop_loss":
                    data[main_key] = parse_number(value_str)
                elif main_key in ["asset", "side", "market"]:
                    data[main_key] = value_str.upper()
                else:
                    data[main_key] = value_str
        except (ValueError, IndexError) as e:
            log.warning("Could not parse line in editor mode (%s)", type(e).__name__)
            continue

    required_keys = ["asset", "side", "entry", "stop_loss", "targets"]
    if not all(data.get(k) for k in required_keys):
        return None

    data.setdefault("market", "Futures")
    data.setdefault("order_type", "LIMIT")
    return data

def normalize_edit_targets_text(text: str) -> List[str]:
    """Tokens for the Telegram target edit. Accepts '91k@50 93k@50', '91k @ 50, 93k @ 50' and
    '91k 50% 93k 50%' (a bare 'N%' after a price is that target's close share). The old handler put spaces
    around '@', which turned every 'price@share' into a price token plus a phantom target priced at the share
    (50 -> a target at 50). Output tokens are 'price' or 'price@share', ready for parse_targets_list."""
    import re
    s = (text or "").replace(",", " ")
    s = re.sub(r"\s*@\s*", "@", s)
    tokens: List[str] = []
    for raw in s.split():
        if re.fullmatch(r"\d+(?:\.\d+)?%", raw) and tokens and "@" not in tokens[-1]:
            tokens[-1] = tokens[-1] + "@" + raw
        else:
            tokens.append(raw)
    return tokens


_REC_FIELDS_AR = ("الأصل", "الاتجاه LONG أو SHORT", "سعر الدخول", "وقف الخسارة", "هدف واحد على الأقل")


def rec_format_error(text: str) -> str:
    """Where a /rec line broke, in Arabic, with a recent-market example."""
    parts = _normalize_text(text or "").split()
    example = "مثال على التنسيق فقط — الأسعار توضيحية وليست سعر السوق الحالي (عدّلها لسعرك): BTCUSDT LONG 97000 95500 99000@50 101000@50"
    if len(parts) < 5:
        missing = _REC_FIELDS_AR[len(parts)] if len(parts) < len(_REC_FIELDS_AR) else _REC_FIELDS_AR[-1]
        return f"السطر ناقص عند الموضع {len(parts) + 1}: يلزم {missing}. الترتيب: الأصل، الاتجاه، الدخول، الوقف، الأهداف.\n{example}"
    if parts[1].upper() not in ("LONG", "SHORT"):
        return f"الموضع 2 (الاتجاه) غير صالح: «{parts[1]}»؛ اكتب LONG أو SHORT.\n{example}"
    for index, label in ((2, "سعر الدخول"), (3, "وقف الخسارة")):
        try:
            if parse_number(parts[index]) <= 0:
                raise ValueError
        except Exception:
            return f"الموضع {index + 1} ({label}) غير صالح: «{parts[index]}»؛ اكتب رقماً موجباً.\n{example}"
    for offset, token in enumerate(parts[4:], start=5):
        try:
            if not parse_targets_list([token]):
                raise ValueError
        except ValueError as exc:
            if str(exc) == SHARE_PRECISION_REFUSAL_AR:
                return f"الموضع {offset} (هدف): {SHARE_PRECISION_REFUSAL_AR}\n{example}"
            return (f"الموضع {offset} (هدف) غير صالح: «{token}»؛ اكتب سعر الهدف، "
                    f"وحصته بعد @ إن أردتها مثل 99000@50.\n{example}")
        except Exception:
            return (f"الموضع {offset} (هدف) غير صالح: «{token}»؛ اكتب سعر الهدف، "
                    f"وحصته بعد @ إن أردتها مثل 99000@50.\n{example}")
    return f"تعذّرت قراءة السطر. الترتيب: الأصل، الاتجاه، الدخول، الوقف، الأهداف.\n{example}"


def editor_format_error(text: str) -> str:
    """Which named Arabic editor line is missing/invalid."""
    labels = {"asset": "الأصل", "side": "الاتجاه", "entry": "الدخول",
              "stop_loss": "وقف الخسارة", "targets": "الأهداف"}
    seen = {}
    for raw_line in (text or "").strip().split("\n"):
        line = _normalize_text(raw_line)
        if ":" in line:
            key, value = line.split(":", 1)
            seen[key.strip().lower()] = value.strip()
    aliases = {"asset": ("asset", "symbol", "أصل", "الأصل", "رمز", "الرمز"),
               "side": ("side", "type", "اتجاه", "الاتجاه", "نوع", "النوع"),
               "entry": ("entry", "سعر الدخول", "دخول", "الدخول"),
               "stop_loss": ("stop_loss", "stop", "sl", "وقف الخسارة", "وقف", "الوقف"),
               "targets": ("targets", "tps", "أهداف", "اهداف", "الأهداف", "الاهداف")}
    missing = [labels[k] for k, names in aliases.items() if not any(seen.get(n) for n in names)]
    example = ("مثال على التنسيق فقط — الأسعار توضيحية وليست سعر السوق الحالي (عدّلها لسعرك):\n"
               "الأصل: BTCUSDT\nالاتجاه: LONG\nالدخول: 97000\nوقف الخسارة: 95500\nالأهداف: 99000@50 101000@50")
    targets_value = next((seen[n] for n in (*aliases["targets"], "الأهداف", "الاهداف") if seen.get(n)), "")
    try:
        parse_targets_list(targets_value.split())
    except ValueError as exc:
        if str(exc) == SHARE_PRECISION_REFUSAL_AR:
            return SHARE_PRECISION_REFUSAL_AR + "\n" + example
    if missing:
        return "المحرر ناقص عند سطر: " + "، ".join(missing) + ".\n" + example
    return "تعذّرت قراءة قيمة في المحرر؛ راجع الأرقام والاتجاه LONG أو SHORT.\n" + example
