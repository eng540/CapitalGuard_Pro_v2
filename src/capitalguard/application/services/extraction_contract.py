"""Extraction data contract v1 (pure code, no AI, no network).

An extraction (by the AI reader alone; stage 8 deleted the local parser) is described field by field:
  value   what was extracted (string) or None
  status  EXTRACTED  the value is found in the source text (a span is recorded)
          INFERRED   the value is present but cannot be found in the source (derived, defaulted or invented)
          MISSING    no value
          CONFLICTING  two readings disagree on this field (decision.conflicts names it)
  method  "ai" | "none"  (historical "local_parser" records stay readable, never produced)
  source  {"kind": "text", "span": [start, end]} when found, else None

The status is decided by the system by comparing the value with the source text. The model's own claim is never
trusted for it. The contract holds values and character offsets only: no provider text, no message text. The
sha256 of the source links it to the staged message so every field is traceable to its place in the original.
Images: the same shape with source kind "image" is reserved; the AI side of images is not wired here.
"""
from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

CONTRACT_VERSION = "extraction-contract-v1"
EXTRACTED, INFERRED, MISSING, CONFLICTING = "EXTRACTED", "INFERRED", "MISSING", "CONFLICTING"
METHOD_AI, METHOD_NONE = "ai", "none"
STATUSES = frozenset({EXTRACTED, INFERRED, MISSING, CONFLICTING})

_NUM = re.compile(r"(?<![\w.])(\d[\d,]*(?:\.\d+)?)(?:\s?([kKmM])(?![A-Za-z0-9]))?")
_SUFFIX = {"k": Decimal(1000), "m": Decimal(1000000)}


def _num_value(m: "re.Match") -> Optional[Decimal]:
    """Numeric value of a _NUM match; a k or m suffix (64.5k) multiplies it, so the span binds the written price."""
    base = _dec(m.group(1))
    if base is None:
        return None
    suffix = (m.group(2) or "").lower()
    return base * _SUFFIX[suffix] if suffix else base
_SIDE_WORDS = {
    "LONG": ("long", "buy", "شراء", "لونج"),
    "SHORT": ("short", "sell", "بيع", "شورت"),
}
_AR_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩٫٬", "0123456789.,")


def _dec(value: Any) -> Optional[Decimal]:
    try:
        return Decimal(str(value).replace(",", "").strip())
    except (InvalidOperation, ValueError):
        return None


_ROLE_PATTERNS = {
    "entry": r"entry|enter|buy|sell|at|@|دخول|الدخول|شراء|بيع",
    "stop_loss": r"sl|stop\s*loss|stoploss|stop|invalidation|invalidated|close\s+(?:below|above)|وقف|ستوب|إيقاف|ايقاف",
    "target": r"🎯|tp\s*\d*|targets?|tgt|take\s*profit|الهدف\s*\d*|هدف|اهداف|أهداف",
}
_ROLE_RE = re.compile(
    "|".join(f"(?P<{k}>(?<![A-Za-z]){v}(?![A-Za-z]))" for k, v in _ROLE_PATTERNS.items()), re.IGNORECASE
)
_WINDOW = 45


def _role_of_number(text: str, start: int) -> Optional[str]:
    """Role named by the nearest marker before the number (entry, stop_loss or target), or None."""
    last = None
    for m in _ROLE_RE.finditer(text[max(0, start - _WINDOW):start]):
        last = m
    return last.lastgroup if last else None


def _find_number(text: str, value: Any, used: set, role: Optional[str] = None, local_value: Any = None) -> tuple:
    """Return (span, basis). With a role, the number must sit under that role's marker, or equal the deterministic evidence
    marking's observed value for the field. A number that only appears somewhere else in the text does not count."""
    target = _dec(value)
    if target is None:
        return None, None
    anywhere = None
    unmarked = None
    for m in _NUM.finditer(text):
        if m.start() in used or _num_value(m) != target:
            continue
        nearest = _role_of_number(text, m.start())
        if role is None or nearest == role:
            used.add(m.start())
            return [m.start(), m.end()], "role_marker" if role else "text"
        anywhere = anywhere or m
        if nearest is None:
            unmarked = unmarked or m
    if anywhere is not None and local_value is not None and _dec(local_value) == target:
        used.add(anywhere.start())
        return [anywhere.start(), anywhere.end()], "evidence_agreement"
    if unmarked is not None:
        # The model's number is literally in the post and NO role word sits near it (unlabeled levels, arrows). The model
        # decides the role. A number that sits under a DIFFERENT explicit role word stays rejected (TP1 read as entry),
        # and a number that is not in the text at all is removed as invented.
        used.add(unmarked.start())
        return [unmarked.start(), unmarked.end()], "text_no_role_marker"
    return None, None


def _word(text: str, needle: str) -> Optional[list]:
    m = re.search(r"(?<![A-Za-z0-9])" + re.escape(needle) + r"(?![A-Za-z0-9])", text, re.IGNORECASE)
    return [m.start(), m.end()] if m else None


def _find_asset(text: str, asset: Any) -> Optional[list]:
    a = str(asset or "").upper()
    if not a:
        return None
    for needle in (a, a[:-4] if a.endswith("USDT") and len(a) > 4 else None):
        if needle:
            span = _word(text, needle)
            if span:
                return span
    return None


def _find_side(text: str, side: Any) -> Optional[list]:
    for word in _SIDE_WORDS.get(str(side or "").upper(), ()):
        if word.isascii():
            span = _word(text, word)
        else:
            i = text.find(word)
            span = [i, i + len(word)] if i >= 0 else None
        if span:
            return span
    return None


def _field(value: Any, span: Optional[list], method: str, conflicting: bool = False, derived: bool = False,
           observed: bool = False, basis: Optional[str] = None) -> dict:
    if value is None or str(value) == "":
        return {"value": None, "status": CONFLICTING if conflicting else MISSING, "method": METHOD_NONE, "source": None}
    status = CONFLICTING if conflicting else (EXTRACTED if ((span or observed or basis) and not derived) else INFERRED)
    if span:
        source = {"kind": "text", "span": span}
    elif observed or basis:
        source = {"kind": "text", "span": None, "basis": basis or "parser_observed"}
    else:
        source = None
    return {"value": str(value), "status": status, "method": method, "source": source}


def _side_proven_by_geometry(data: dict) -> bool:
    """The direction of a plan whose written prices allow exactly one side (stop and every target on opposite sides of
    the entry) is a fact of the text, not an inference: 'enter 10, stop 9, target 11' IS a long. Used only when every
    price was itself found in the text, so an invented geometry can never certify a side."""
    entry, stop = _dec(data.get("entry")), _dec(data.get("stop_loss"))
    targets = [v for v in (_dec(t.get("price") if isinstance(t, dict) else t) for t in (data.get("targets") or [])) if v is not None]
    if entry is None or stop is None or not targets:
        return False
    side = str(data.get("side") or "").upper()
    if side == "LONG":
        return stop < entry and all(t > entry for t in targets)
    if side == "SHORT":
        return stop > entry and all(t < entry for t in targets)
    return False


def build_contract(
    raw_text: str,
    data: Optional[dict],
    *,
    method: str,
    conflicts: tuple = (),
    allocation_provenance: Optional[list] = None,
    model_info: Optional[dict] = None,
    sha256: Optional[str] = None,
    local_data: Optional[dict] = None,
) -> dict:
    """Describe `data` (asset, side, entry, stop_loss, targets[, leverage]) against `raw_text`."""
    text = (raw_text or "").translate(_AR_DIGITS)
    data = data or {}
    conf = set(conflicts or ())
    used: set = set()
    local = local_data or {}
    local_targets = [t.get("price") if isinstance(t, dict) else t for t in (local.get("targets") or [])]
    entry_span, _ = _find_number(text, data.get("entry"), used, "entry", local.get("entry"))
    stop_span, _ = _find_number(text, data.get("stop_loss"), used, "stop_loss", local.get("stop_loss"))
    side_span = _find_side(text, data.get("side"))
    fields: dict[str, Any] = {
        "asset": _field(data.get("asset"), _find_asset(text, data.get("asset")), method, "asset" in conf),
        "entry": _field(data.get("entry"), entry_span, method, "entry" in conf),
        "stop_loss": _field(data.get("stop_loss"), stop_span, method, "stop_loss" in conf),
    }
    targets = []
    prov = allocation_provenance or []
    for i, t in enumerate(data.get("targets") or []):
        price = t.get("price") if isinstance(t, dict) else t
        pct = t.get("close_percent") if isinstance(t, dict) else None
        p = prov[i] if i < len(prov) else None
        pct_extracted = p in ("SOURCE_MARKER", "SOURCE_BARE_TOKEN")
        t_span, _ = _find_number(text, price, used, "target", local_targets[i] if i < len(local_targets) else None)
        targets.append({
            "price": _field(price, t_span, method, "targets" in conf),
            "close_percent": _field(pct, None, method, "close_percent" in conf or "close_percent_unbound" in conf,
                                    derived=not pct_extracted, observed=pct_extracted),
        })
    # Side not written as a word: verified by the plan's own geometry when every price was found in the text
    # (compatibility-mark rule, Waffar items 161/166). Otherwise it stays INFERRED and the gate flags it.
    side_basis = None
    if side_span is None and data.get("side") and entry_span and stop_span and targets \
            and all(t["price"]["status"] == EXTRACTED for t in targets) and _side_proven_by_geometry(data):
        side_basis = "plan_geometry"
    fields["side"] = _field(data.get("side"), side_span, method, "side" in conf, basis=side_basis)
    fields["targets"] = targets
    # AI-carried entry levels verify against the text like every other price:
    # a level the post does not state is INFERRED and named by the gate.
    entry_levels = []
    for lv in data.get("entry_levels") or data.get("entries") or []:
        price = lv.get("price") if isinstance(lv, dict) else lv
        weight = lv.get("weight_pct", lv.get("weight", lv.get("pct"))) if isinstance(lv, dict) else None
        if _dec(price) is not None and _dec(price) == _dec(data.get("entry")) and entry_span:
            lv_span = entry_span  # level 1 is the scalar entry itself
        else:
            lv_span, _ = _find_number(text, price, used, "entry")
        weight_observed = bool(_dec(weight) is not None and re.search(
            rf"(?<![\w.]){re.escape(format(_dec(weight).normalize(), 'f'))}\s*%", text))
        entry_levels.append({
            "price": _field(price, lv_span, method, "entry_levels" in conf),
            "weight_pct": _field(weight, None, method, "entry_levels" in conf,
                                 derived=not weight_observed, observed=weight_observed),
        })
    if entry_levels:
        fields["entry_levels"] = entry_levels
    lev = data.get("leverage")
    if lev:
        m = re.search(r"\d+", str(lev))
        fields["leverage"] = _field(lev, _find_number(text, m.group(0), set())[0] if m else None, method)
    missing = [k for k in ("asset", "side", "entry", "stop_loss") if fields[k]["status"] == MISSING]
    if not targets:
        missing.append("targets")
    return {
        "version": CONTRACT_VERSION,
        "source_sha256": sha256,
        "method": method,
        "model_info": model_info or None,
        "fields": fields,
        "missing": missing,
        "inferred": _names(fields, INFERRED),
        "conflicting": _names(fields, CONFLICTING),
    }


def _names(fields: dict, status: str) -> list:
    out = []
    for k, v in fields.items():
        if k in ("targets", "entry_levels"):
            for i, t in enumerate(v, 1):
                out.extend(f"{k}[{i}].{n}" for n, f in t.items() if f["status"] == status)
        elif v["status"] == status:
            out.append(k)
    return out


def validate_contract(contract: Any) -> list:
    """Return a list of problems (empty = well formed). Checked by the system on every contract it receives."""
    problems: list = []
    if not isinstance(contract, dict) or contract.get("version") != CONTRACT_VERSION:
        return ["bad_version"]
    fields = contract.get("fields")
    if not isinstance(fields, dict):
        return ["no_fields"]

    def check(name: str, f: Any) -> None:
        if not isinstance(f, dict) or f.get("status") not in STATUSES:
            problems.append(f"{name}:bad_status")
            return
        if f["status"] == EXTRACTED and not (f.get("source") and (f["source"].get("span") or f["source"].get("basis"))):
            problems.append(f"{name}:extracted_without_source")
        if f["status"] == MISSING and f.get("value") is not None:
            problems.append(f"{name}:missing_with_value")

    for key in ("asset", "side", "entry", "stop_loss"):
        check(key, fields.get(key))
    for i, t in enumerate(fields.get("targets") or [], 1):
        check(f"targets[{i}].price", t.get("price"))
        check(f"targets[{i}].close_percent", t.get("close_percent"))
    for i, t in enumerate(fields.get("entry_levels") or [], 1):
        check(f"entry_levels[{i}].price", t.get("price"))
        check(f"entry_levels[{i}].weight_pct", t.get("weight_pct"))
    return problems


PRICE_FIELDS = ("entry", "stop_loss")


def unverified_price_fields(contract: dict) -> list:
    """Names of price fields (entry, stop_loss, targets[i]) whose value is present but not EXTRACTED."""
    out = []
    fields = (contract or {}).get("fields") or {}
    for k in PRICE_FIELDS:
        f = fields.get(k) or {}
        if f.get("value") is not None and f.get("status") != EXTRACTED:
            out.append(k)
    for i, t in enumerate(fields.get("targets") or [], 1):
        f = (t or {}).get("price") or {}
        if f.get("value") is not None and f.get("status") != EXTRACTED:
            out.append(f"targets[{i}]")
    for i, t in enumerate(fields.get("entry_levels") or [], 1):
        f = (t or {}).get("price") or {}
        if f.get("value") is not None and f.get("status") != EXTRACTED:
            out.append(f"entry_levels[{i}]")
    return out
