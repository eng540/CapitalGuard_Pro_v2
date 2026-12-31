"""Explicit routing contract for historical-intake TEXT: AI-first, the only reading path.

The AI service is the sole reader (owner direction 2026-11-30: AI first for understanding, deterministic engines
validate; owner order 2026-12-02 / 50594998: the local rules reader never produces a decision; 2026-12-05: the
legacy local-first path is removed — no second reader, no local fallback).

Outcomes:
- AI_PARSED           the AI service returned a complete, consistent signal; staged as the single record.
- NON_SIGNAL          the AI service found no signal, or read the post as non-trade commentary. Nothing is staged.
- PROVIDER_FAILURE    the AI service is not configured or failed (transport, HTTP error, unreadable, unusable or
                      inconsistent reply). Nothing is staged. Never reported as "not a signal"; the retry queue
                      and the sweeper own the next attempt.
Provider text is never returned, logged or stored; only the failure class is.
"""
from __future__ import annotations

import asyncio
import logging
import time
import math
import re
from collections import Counter
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
from typing import Any, Awaitable, Callable, Optional

from capitalguard.infrastructure.observability.swallow import log_swallowed as _log_swallowed

log = logging.getLogger(__name__)

from capitalguard.application.services.financial_consistency_service import FinancialConsistencyService

AI_PARSED = "AI_PARSED"
NON_SIGNAL = "NON_SIGNAL"
TARGET_OBSERVATION = "TARGET_OBSERVATION"
PROVIDER_FAILURE = "PROVIDER_FAILURE"


# Overall wall-clock bound for one AI call (connect + send + read + any slow-drip body). httpx timeouts are per phase,
# so this is the real total. Cancellation of the surrounding task is NOT swallowed.
AI_TOTAL_DEADLINE_SECONDS = 25.0
# The AI service answers HTTP 200 with status "error" both for "no signal" and, with this error_code, for an internal
# validation failure. Only the second is a provider failure.
AI_FAILURE_ERROR_CODES = frozenset({
    "validation_error", "provider_rate_limited", "provider_unavailable", "llm_unexpected",
    # set by ImageParsingService for its own transport and relay failures
    "image_service_not_configured", "telegram_file_unavailable", "ai_http_error", "ai_unreachable", "ai_unexpected",
})


class AiRateLimitedError(Exception):
    """The ai-service answered 429 (its providers are rate-limited). Carries the provider's own wait hint
    (Retry-After seconds) when the ai-service passed one through. Subclassed usage keeps the recorded failure
    class explicit below; it is never recorded under this type's name."""
    def __init__(self, retry_after_seconds=None, provider_usage=None):
        super().__init__("rate_limited")
        self.retry_after_seconds = retry_after_seconds
        # Measured usage of the failed request, when ai-service reported it.
        self.provider_usage = provider_usage


class AiProviderError(Exception):
    """The AI service could not give a usable reply (class only; no provider text)."""


@dataclass(frozen=True)
class RoutingDecision:
    outcome: str
    stage: bool
    parse_status: str
    parser_path: str
    data: dict[str, Any]
    failure_class: Optional[str] = None
    # On AI_PROVIDER_RATE_LIMITED: the provider's own wait hint in seconds, when the ai-service passed one
    # through. The deferred-read sweeper pauses the receipt until then instead of burning retries.
    retry_after_seconds: Optional[float] = None
    # On AI_UNVERIFIED (the flag-only gate): the model's reading as given (values only, never provider text) and
    # the names of the price fields the gate could not bind to the source text, so review sees what is unverified.
    ai_candidate: Optional[dict[str, Any]] = None
    conflicts: tuple[str, ...] = ()


def _dec(value: Any) -> Optional[Decimal]:
    if value is None or isinstance(value, bool):
        return None
    try:
        d = Decimal(str(value).translate(str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")).replace(",", "").replace("_", "").strip())
    except (InvalidOperation, ValueError):
        return None
    return d if d.is_finite() and d > 0 else None


_SIDE_ALIASES = {"LONG": "LONG", "BUY": "LONG", "شراء": "LONG",
                 "SHORT": "SHORT", "SELL": "SHORT", "بيع": "SHORT"}


def _side_verdict(value: Any) -> tuple[str, Optional[str]]:
    """The one side contract, identical in ai-service _classify_llm_output
    (separate deployable, same semantics): ("missing", None) only for
    absent/null/empty/whitespace-only -- kept partial as
    direction_missing; ("ok", LONG|SHORT) for one exact alias token;
    ("conflict", None) when exact alias tokens state both directions --
    kept partial as direction_conflicting, never resolved or saved as
    missing; ("malformed", None) for any present non-string ([], a list
    of sides), any non-alias token ("BUYER SELLER" contains BUY/SELL only
    as substrings), or any non-whitespace content with no alias token at
    all (separator-only values such as "/" or "---" are stated content,
    not absence) -- rejected, never saved as missing. No value invented."""
    if value is None:
        return "missing", None
    if not isinstance(value, str):
        return "malformed", None
    if not value.strip():
        return "missing", None
    tokens = [t for t in re.split(r"[\s/_,;|+\-:]+", value.strip().upper()) if t]
    if not tokens:
        return "malformed", None  # separator-only: non-whitespace, no alias token
    if any(t not in _SIDE_ALIASES for t in tokens):
        return "malformed", None
    directions = {_SIDE_ALIASES[t] for t in tokens}
    if len(directions) == 2:
        return "conflict", None
    if len(tokens) != 1:
        return "malformed", None  # repeated same-direction tokens are not a stated side
    return "ok", directions.pop()


def _hydrate(raw: Any, *, retain_missing_stop: bool = False) -> Optional[dict[str, Any]]:
    if not isinstance(raw, dict):
        return None
    asset = raw.get("asset")
    _side_kind, _side_canonical = _side_verdict(raw.get("side"))
    _side_flag = raw.get("side_conflict", False)
    if _side_kind == "malformed" or not isinstance(_side_flag, bool) or (_side_kind == "ok" and _side_flag):
        return None  # a malformed/contradictory side is rejected, never saved as missing
    side = _side_canonical if _side_kind == "ok" else None
    entry, stop = _dec(raw.get("entry")), _dec(raw.get("stop_loss"))
    if (raw.get("entry") not in (None, "") and (entry is None or entry <= 0)) or (raw.get("stop_loss") not in (None, "") and (stop is None or stop <= 0)):
        return None  # an explicitly stated unusable number is not an absent field
    entry_kind = str(raw.get("entry_kind") or "").strip().upper()
    # The model decides (register D04): entry_kind MARKET/ZONE with no number is an entry at the post-time candle
    # price; the handler fetches and fills it. Any other kind without a price is unusable.
    market_pending = entry is None and entry_kind in {"MARKET", "ZONE"}
    targets = []
    for t in raw.get("targets") or []:
        if not isinstance(t, dict) or "price" not in t:
            return None  # only an explicit {price: null} is a priceless target
        if t.get("price") is None:
            price = None  # target stated without a price: position kept, price explicitly absent
        else:
            price = _dec(t.get("price"))
            if price is None:
                return None  # a stated but unusable price is not an absent one
        raw_pct = t.get("close_percent")
        if raw_pct in (None, ""):
            pct = None  # a share the AI reading omitted stays null, never 0
        else:
            try:
                pct = float(raw_pct)
            except (TypeError, ValueError):
                return None
            if not math.isfinite(pct):  # NaN/inf close_percent would crash or fool the consistency arithmetic
                return None
        targets.append({"price": price, "close_percent": pct})
    # A partial plan is still a reading (plan 3.4 v2): a missing asset or a
    # missing/conflicting direction does not prove the post is not a
    # recommendation, so the fields that ARE present are kept and the absent
    # ones stay null with a named partial_reason. Nothing is guessed. Only a
    # reading with no level at all and no asset/direction carries nothing.
    # Direction reasons are re-derived from the side verdict, never carried
    # stale or doubled: missing stays direction_missing, a stated conflict
    # (or the serialized side-null + side_conflict form) is
    # direction_conflicting, a stated direction carries neither.
    partial_reasons = [r for r in (raw.get("partial_reasons") or [])
                       if isinstance(r, str) and r not in ("direction_missing", "direction_conflicting")]
    side_conflict = _side_kind == "conflict" or (_side_kind == "missing" and _side_flag)
    if side is None:
        partial_reasons.append("direction_conflicting" if side_conflict else "direction_missing")
    if not isinstance(asset, str) or not asset.strip():
        asset = None
        if "asset_missing" not in partial_reasons:
            partial_reasons.append("asset_missing")
    if any(t["price"] is None for t in targets) and "target_price_missing" not in partial_reasons:
        partial_reasons.append("target_price_missing")
    if asset is None and side is None and entry is None and stop is None and not targets and not market_pending:
        return None
    if asset is not None:
        asset = asset.strip().upper().replace("/", "").replace("-", "").replace(" ", "")
    if asset is not None and asset.endswith((".P", ".PERP")):
        asset = asset.rsplit(".", 1)[0]   # the perpetual marker (BTCUSDT.P) is not part of the symbol; without this it became BTCUSDT.PUSDT
        if not asset:
            return None  # a bare ".P" is a stated unusable asset, not an absent one
    from capitalguard.application.services.historical_channel_classification import aggregate_index_of
    _aggregate = aggregate_index_of(asset) if asset else None
    if asset is None:
        pass
    elif _aggregate:
        asset = _aggregate  # aggregate index: USDT is never appended to it
    elif asset.endswith("USTD") and not asset.endswith("USDT"):
        asset = asset[:-4] + "USDT"   # the common USTD typo (CKB/USTD) is the USDT pair
    elif asset.endswith("USD") and not asset.endswith(("USDT", "USDC")):
        asset = asset[:-3] + "USDT"   # XRP/USD and XRP USD both mean the USDT pair in this system
    elif not asset.endswith(("USDT", "USDC")):
        asset += "USDT"   # a bare base (XRP) is the USDT pair; the contract still matches the written base in the text
    out = {"asset": asset, "side": side, "entry": entry, "stop_loss": stop, "targets": targets}
    if partial_reasons:
        out["partial_reasons"] = partial_reasons
    if side_conflict:
        out["side_conflict"] = True
    raw_market = str(raw.get("market") or "").strip().upper()
    market = {"FUTURE": "FUTURES", "PERP": "FUTURES", "PERPETUAL": "FUTURES",
              "العقود الآجلة": "FUTURES", "عقود آجلة": "FUTURES", "فيوتشر": "FUTURES",
              "السوق الفوري": "SPOT", "فوري": "SPOT", "سبوت": "SPOT"}.get(raw_market, raw_market)
    if market in {"SPOT", "FUTURES"}:
        out["market"] = market
    # The reading's own order_type travels with it (form normalised only):
    # dropping it left a deterministic text selector as the only source of
    # STOP_MARKET/BREAKOUT, which the owner correction abolishes.
    _order_raw = raw.get("order_type")
    _order_evidence = raw.get("order_type_evidence")
    if isinstance(_order_raw, dict):
        _order_evidence = _order_raw.get("evidence", _order_evidence)
        _order_raw = _order_raw.get("value")
    _order = re.sub(r"[ _-]+", "_", str(_order_raw or "").strip().upper())
    if _order in {"LIMIT", "MARKET", "STOP_MARKET", "BREAKOUT"}:
        out["order_type"] = _order
        # The reading's quoted evidence travels with the value so the routing
        # gate can bind it to the original text (reviewer HOLD 19722).
        if isinstance(_order_evidence, str) and _order_evidence.strip():
            out["order_type_evidence"] = _order_evidence.strip()
    high = _dec(raw.get("entry_high")) if raw.get("entry_high") not in (None, "") else None
    if high is not None and high > 0 and high != entry:
        out["entry_high"] = high  # second entry of the same post = entry range (owner 50771990, option 1)
    # The AI reading's own entry levels travel as written (price + stated
    # weight or None): saved into the record and consumed by G5/G6. Local
    # code never completes a level or weight from the raw text (19:52); a
    # malformed stated level voids the list so the plan blocks by name
    # downstream instead of simulating a silently shortened ladder.
    _raw_levels = raw.get("entry_levels") or raw.get("entries") or raw.get("entry_terms")
    if isinstance(_raw_levels, list) and _raw_levels:
        _levels = []
        for _item in _raw_levels:
            if isinstance(_item, dict):
                if _item.get("price_to") not in (None, ""):
                    _levels = []
                    break
                _price = _dec(_item.get("price"))
                _weight_raw = _item.get("weight_pct", _item.get("weight", _item.get("pct")))
            else:
                _price, _weight_raw = _dec(_item), None
            if _price is None:
                _levels = []
                break
            if _weight_raw in (None, ""):
                _weight = None
            else:
                try:
                    _weight = Decimal(str(_weight_raw).replace(",", "").strip().rstrip("%"))
                except (InvalidOperation, ValueError):
                    _levels = []
                    break
                if not _weight.is_finite():
                    _levels = []
                    break
            _levels.append({"price": _price, "weight_pct": _weight})
        if len(_levels) >= 2:
            out["entry_levels"] = _levels
    from capitalguard.application.services.stop_close_evidence import normalize_stop_close
    close_tf = normalize_stop_close(raw.get("stop_close"))
    if close_tf:
        out["stop_close"] = close_tf  # verified against the post text by the gate; never used unverified
    for _k, _allowed in (("message_kind", {"SIGNAL", "ANALYSIS", "UPDATE", "CLOSED_REPORT", "TEST", "SHOWCASE", "TARGET_HIT"}),
                         ("entry_kind", {"MARKET", "LIMIT", "ZONE", "LADDER"}),
                         ("event_kind", {"INITIAL", "LIVE_UPDATE", "TARGET_HIT", "CLOSED"})):
        _v = str(raw.get(_k) or "").strip().upper()
        if _v in _allowed:
            out[_k] = _v  # carried and stored only: step 0 of the model-decides plan, no behaviour reads it yet
    _claim = str(raw.get("claim_kind") or "").strip().upper()
    if _claim in {"NONE", "TARGET_HIT", "PROFIT_CLAIM", "CLOSED_RESULT", "PARTIAL_PROFIT"}:
        out["claim_kind"] = _claim  # what the post claims, never proof it happened
    _lev = raw.get("leverage")
    if isinstance(_lev, str) and _lev.strip():
        out["leverage"] = _lev.strip()  # raw as written ("20x", "3/5x"); never computed or chosen
    elif isinstance(_lev, (int, float)) and not isinstance(_lev, bool):
        out["leverage"] = _lev
    try:
        _plans = int(raw.get("signal_count") or 1)
    except (TypeError, ValueError):
        _plans = 1
    if _plans >= 2:
        out["signal_count"] = _plans
    _basis = str(raw.get("values_basis") or "").strip().upper()
    if _basis in {"STATED", "CHART"}:
        out["values_basis"] = _basis  # CHART = levels read off a chart the post shows: kept, and marked inferred
    return out


def _apply_unit_fix(text: str, hydrated: dict) -> dict:
    """Explicit-suffix (k/M/B) expansion only, always on: the suffix in the
    source is the evidence, so no general flag gates it and no bare number
    is ever rescaled by guessing."""
    from capitalguard.application.services.signal_text_facts import fix_units

    fixed, notes = fix_units(text, hydrated)
    if notes:
        fixed = dict(fixed)
        fixed["unit_fix"] = [f"{n['field']}:{n['basis']}" for n in notes]
    return fixed


def _consistency_report(consistency: FinancialConsistencyService | None, hydrated: dict[str, Any]) -> Optional[Any]:
    """Run the deterministic consistency check. Provider-controlled numerics must never crash intake: any
    arithmetic/type failure inside the check is treated as inconsistent data, not an uncaught exception."""
    try:
        return (consistency or FinancialConsistencyService()).check(
            side=hydrated["side"], entry=hydrated["entry"], stop_loss=hydrated["stop_loss"], targets=hydrated["targets"]
        )
    except (ArithmeticError, ValueError, TypeError):
        return None


class _NoLocalReading:
    parse_status = "UNPARSED"
    parser_path = "none"
    confidence_score = 0
    data: dict = {}
    errors: tuple = ()


NO_LOCAL = _NoLocalReading()


_CARRY_KEYS = ("exit_price", "reported_pnl_pct")   # facts of a closing post, not a reading of a recommendation
_PCT_IN_TEXT = re.compile(r"(?<![\w.])([0-9]+(?:\.[0-9]+)?)\s*%")
# The @N share syntax on a target row ("TP1: 49400 @50.0", "@50%" alike —
# the target-row parser accepts both) is a printed share exactly like
# "50%"; entry-leg @weights never count here.
_AT_SHARE_IN_TARGET_ROW = re.compile(
    r"(?im)^[^\n]*(?:\bTP\s*\d|\btarget\b|هدف)[^\n]*?@\s*([0-9]+(?:\.[0-9]+)?)\s*%?\s*$")


def _carry_closing_facts(local_data: dict[str, Any], hydrated: dict[str, Any]) -> dict[str, Any]:
    """exit_price / reported_pnl_pct of a closing post (stated by the post). Carried only when they agree with the AI
    record: a reported result must have the sign that the exit price gives for the AI's side and entry. Otherwise both
    are dropped."""
    try:
        exit_price = local_data.get("exit_price")
        pnl = local_data.get("reported_pnl_pct")
        out: dict[str, Any] = {}
        if exit_price is None and pnl is None:
            return out
        ep = float(exit_price) if exit_price is not None else None
        if ep is not None and not (math.isfinite(ep) and ep > 0):
            return {}
        pv = float(pnl) if pnl is not None else None
        if pv is not None and not math.isfinite(pv):
            return {}
        if pv is not None:
            if ep is None:
                return {}   # a result with no exit price cannot be checked against the AI side
            direction = 1.0 if hydrated["side"] == "LONG" else -1.0
            gain = (ep - float(hydrated["entry"])) * direction
            if (gain > 0 and pv < 0) or (gain < 0 and pv > 0):
                return {}
        if exit_price is not None:
            out["exit_price"] = exit_price
        if pnl is not None:
            out["reported_pnl_pct"] = pnl
        return out
    except (TypeError, ValueError):
        return {}


def _mark_stated_splits(hydrated: dict[str, Any], text: str) -> dict[str, Any]:
    """Mark, never fill (owner 2026-12-22 19:52): local raw-text evidence only
    verifies a close_percent set the AI reading itself carries. A complete set
    (sums to 100, not the trivial 0..0/100 default) whose every non-zero value
    is printed as N% in the message is marked `pct_observed`; anything else
    stays unobserved for the downstream gate to flag/block money on. Shares
    printed in the raw text but absent from the AI reading are never copied
    in: an absent/default share stays null in the reading, the equal split
    remains a separate labeled scenario, and only an AI-carried share (here)
    or a documented human correction (downstream) enters the contract."""
    targets = [dict(t) for t in (hydrated.get("targets") or [])]
    if not targets:
        return dict(hydrated)
    vals = []
    for t in targets:
        try:
            v = float(t.get("close_percent"))
        except (TypeError, ValueError):
            v = float("nan")
        vals.append(v)
    if not all(math.isfinite(v) for v in vals):   # None / NaN = not stated: stays null
        for t, v in zip(targets, vals):
            if not math.isfinite(v):
                t["close_percent"] = None
            t["pct_observed"] = False
        return {**hydrated, "targets": targets}
    trivial = all(v == 0.0 for v in vals[:-1]) and vals[-1] == 100.0
    if trivial or all(v == 0.0 for v in vals):
        # Parser/AI default for an unstated split, not a carried share: null
        # for a multi-target split. A single target keeps the 100 convention
        # value, still unobserved (never locally upgraded to stated).
        for t in targets:
            if len(vals) > 1 or all(v == 0.0 for v in vals):
                t["close_percent"] = None
            t["pct_observed"] = False
        return {**hydrated, "targets": targets}
    _text = str(text or "")
    _pct_matches = list(_PCT_IN_TEXT.finditer(_text))
    printed = Counter(float(m.group(1)) for m in _pct_matches)
    # An "@50%" token is one printed share, already counted as a percent
    # above; only @ shares without "%" add a token of their own.
    _pct_starts = {m.start(1) for m in _pct_matches}
    printed.update(float(m.group(1)) for m in _AT_SHARE_IN_TARGET_ROW.finditer(_text)
                   if m.start(1) not in _pct_starts)
    stated = False
    if abs(sum(vals) - 100.0) < 1e-9:
        need = Counter(v for v in vals if v > 0)
        stated = all(printed[v] >= n for v, n in need.items())
        if not stated and len(need) == 1:
            # Owner batch 63130801: "25% each" / "25% لكل هدف" prints the share once for every target. The model
            # reports the equal set; code only verifies the post prints that value with an each-phrase.
            # Numeric comparison (reviewer 15342): "25.0% each" is the same share as 25.
            (only,) = need
            stated = any(float(m.group(1)) == only for m in re.finditer(
                r"(?<![\w.])([0-9]+(?:\.[0-9]+)?)\s*%\s*(?:each|per\s+target|لكل\s+هدف|لكل)",
                str(text or ""), re.IGNORECASE))
    if stated and _carries_price_move_percents(hydrated, targets, vals, str(text or "")):
        # Reviewer blocker 15338: printed percents summing to 100 are not by
        # themselves close shares. A carried value equal (within print
        # rounding) to the price move from entry to its target states the
        # gain, not a portion to close, unless the post explicitly marks it
        # a share (📦 / each-phrase). The set stays unobserved — the unknown
        # share is left unknown, never filled or adopted locally — so it
        # cannot enter official measurement as stated shares.
        stated = False
    for t in targets:
        t["pct_observed"] = stated
    return {**hydrated, "targets": targets}


def _carries_price_move_percents(hydrated, targets, vals, text: str) -> bool:
    """Deterministic arithmetic on reading values only (same rule the
    evidence gate applies to bound shares): True when a carried non-zero
    close_percent equals the entry->target price move within the printed
    token's rounding and carries no explicit share marker."""
    try:
        entry = float(hydrated.get("entry"))
    except (TypeError, ValueError):
        return False
    if not (math.isfinite(entry) and entry > 0):
        return False
    tokens = [(m.group(1), float(m.group(1))) for m in _PCT_IN_TEXT.finditer(text)]
    # Explicit share markers, compared numerically (reviewer 15342: 📦10.0%
    # is the same share as 10; a %g text match dropped it). A 📦 marker
    # binds only on the same line as its own target (price token or TP
    # index on that line); an each-phrase binds the equal share to all.
    lines = [ln for ln in text.splitlines() if ln.strip()] or [text]
    each_values = [float(m.group(1)) for m in re.finditer(
        r"(?<![\w.])([0-9]+(?:\.[0-9]+)?)\s*%\s*(?:each|per\s+target|لكل\s+هدف|لكل)",
        text, re.IGNORECASE)]
    for index, (target, value) in enumerate(zip(targets, vals), 1):
        if not (value > 0):
            continue
        try:
            price = float(target.get("price"))
        except (TypeError, ValueError) as _exc:
            _log_swallowed(log, "historical_ai_routing:share_price_parse", _exc, level=logging.DEBUG)
            continue
        if not (math.isfinite(price) and price > 0):
            continue
        move = abs(price / entry - 1.0) * 100.0
        decimals = max((len(tok.split(".")[1]) if "." in tok else 0
                        for tok, num in tokens if num == value), default=0)
        if abs(value - move) > max(0.05, 0.5 * 10 ** -decimals):
            continue
        marked = value in each_values
        if not marked:
            for line in lines:
                # 📦N% and the @N share syntax ("@50.0" and "@50%" alike)
                # are explicit share markers: a marked share equal to
                # the move stays a share (19168, 19179).
                if not any(float(m.group(1) or m.group(2)) == value
                           for m in re.finditer(
                               r"📦\s*([0-9]+(?:\.[0-9]+)?)\s*%"
                               r"|@\s*([0-9]+(?:\.[0-9]+)?)(?:\s*%)?(?![\w.])", line)):
                    continue
                numbers = [float(n.replace(",", "")) for n in
                           re.findall(r"(?<![\w.])[0-9][0-9,]*(?:\.[0-9]+)?", line)]
                tp_index = re.search(r"(?:TP|target|الهدف)\s*([1-9][0-9]?)", line, re.IGNORECASE)
                if price in numbers or (tp_index and int(tp_index.group(1)) == index):
                    marked = True
                    break
        if not marked:
            return True
    return False

async def route_text_ai_first(
    local: Any,
    text: str,
    ai_call: Optional[Callable[[str], Awaitable[dict]]],
    consistency: FinancialConsistencyService | None = None,
    deadline_seconds: float = AI_TOTAL_DEADLINE_SECONDS,
    *, historical_study: bool = False, retain_missing_stop: bool = False,
    evidence_text: str | None = None,
) -> RoutingDecision:
    """AI-primary routing for historical-intake TEXT, the only reading path (owner direction 2026-11-30: AI first
    for understanding, deterministic engines validate; owner orders 2026-12-02 / 50594998 and 2026-12-05: the local
    rules reader never produces a decision and the legacy local-first path is removed — no second reader, no local
    fallback). `local` is still computed first: it validates the model and carries closing-post facts; it never
    gates, merges with or overrides the model's reading.

    Order:
    1. `ai_call` is None (AI not configured) -> PROVIDER_FAILURE (AI_NOT_CONFIGURED). Never silent, never NON_SIGNAL.
    2. AI success + hydrated + financially consistent -> AI_PARSED: the model's reading, as is, is the single
       record; only the facts of a closing post (exit price, reported result) are carried over from `local`.
    3. AI explicit no-signal -> NON_SIGNAL (AI_NO_SIGNAL). A malformed model answer is NON_SIGNAL with
       failure_class AI_MALFORMED_OUTPUT (recorded, never silent).
    4. AI failure (transport, deadline, unreadable/unusable/inconsistent reply) -> PROVIDER_FAILURE with the
       failure class recorded. A provider failure is never reported as "not a signal".
    Provider text is never returned, logged or stored; only the failure class is.
    """
    if ai_call is None:
        return RoutingDecision(PROVIDER_FAILURE, False, "UNPARSED", local.parser_path, local.data, "AI_NOT_CONFIGURED")

    d = local.data or {}

    def failed(failure: str) -> RoutingDecision:
        return RoutingDecision(PROVIDER_FAILURE, False, "UNPARSED", local.parser_path, local.data, failure)

    try:
        reply = await asyncio.wait_for(ai_call(text), timeout=deadline_seconds)
    except AiRateLimitedError as exc:
        # Recorded under the explicit class name (already in every provider/no-read set), never the type name.
        decision = failed("AI_PROVIDER_RATE_LIMITED")
        return replace(decision, retry_after_seconds=exc.retry_after_seconds)
    except AiProviderError as exc:
        return failed(type(exc).__name__)
    except asyncio.TimeoutError:
        return failed("AI_DEADLINE")
    if not isinstance(reply, dict):
        return failed("BAD_REPLY")
    if reply.get("status") != "success" or not reply.get("data"):
        if reply.get("error_code") == "malformed_output":
            return RoutingDecision(NON_SIGNAL, False, "UNPARSED", local.parser_path, {}, "AI_MALFORMED_OUTPUT")
        if reply.get("error_code") == "multiple_signals":
            # The message holds more than one trade plan: a content verdict (never a provider failure, never a retry).
            # One message = one recommendation; the handler tells the sender to send them separately. Nothing is saved.
            return RoutingDecision(NON_SIGNAL, False, "UNPARSED", local.parser_path, {}, "AI_MULTIPLE_SIGNALS")
        code = str(reply.get("error_code") or "").strip().lower()
        if reply.get("status") == "error" and not reply.get("data") and code == "historical_target_observation":
            if historical_study:
                from .historical_target_study_contract import validate_target_study_candidate
                verified = validate_target_study_candidate(text, reply.get("historical_target_observation"))
                if verified is not None:
                    return RoutingDecision(TARGET_OBSERVATION, True, "PARTIAL", "ai_service", verified)
            return RoutingDecision(NON_SIGNAL, False, "UNPARSED", "ai_service", {}, "AI_TARGET_STUDY_REVIEW")
        if reply.get("status") == "error" and not reply.get("data") and code == "no_signal_suspect":
            # Every reader route said "no signal" while the text carries plan vocabulary and numbers:
            # a named review state, never the plain "no analyzable recommendation" verdict.
            return RoutingDecision(NON_SIGNAL, False, "UNPARSED", "ai_service", {}, "AI_NO_SIGNAL_SUSPECT")
        if reply.get("status") == "error" and not reply.get("data") and code == "non_trade_analysis":
            # Positive commentary classification, not an AI/provider failure and never a trade input.
            _analysis = reply.get("analysis") if isinstance(reply.get("analysis"), dict) else {}
            return RoutingDecision(NON_SIGNAL, False, "UNPARSED", "ai_service",
                                   {"message_kind": "ANALYSIS", "analysis": _analysis},
                                   "AI_NON_TRADE_ANALYSIS")
        # ai-service contract (tests/test_ai_service_error_contract.py): a "no recognisable signal" answer is
        # status=error with NO error_code (or error_code=no_signal); every real failure carries a code.
        answered_no_signal = code == "no_signal" \
            or (reply.get("status") == "error" and not code and reply.get("parser_path_used") == "failed")
        if reply.get("status") == "success" and not reply.get("data"):
            # Empty success is not an explicit no-signal answer.
            return RoutingDecision(NON_SIGNAL, False, "UNPARSED", local.parser_path, {}, "AI_EMPTY_SUCCESS")
        if not answered_no_signal:
            # Anything that is not an explicit "no signal" answer (known or unknown code, or no code) is an AI failure.
            return failed("AI_" + (code.upper() if code and code.replace("_", "").isalnum() and len(code) <= 40 else "UNKNOWN_ERROR"))
        return RoutingDecision(NON_SIGNAL, False, "UNPARSED", local.parser_path, {}, "AI_NO_SIGNAL")
    hydrated = _hydrate(reply.get("data"), retain_missing_stop=retain_missing_stop)
    if hydrated is not None and hydrated.get("signal_count", 1) >= 2:
        # Two plans are never silently reduced to the first one.
        return RoutingDecision(NON_SIGNAL, False, "UNPARSED", "ai_service", {}, "AI_MULTIPLE_SIGNALS")
    if hydrated is not None:
        from capitalguard.application.services.historical_channel_classification import aggregate_analysis_gate
        _gate = aggregate_analysis_gate(text, hydrated)
        if _gate is not None:
            return RoutingDecision(NON_SIGNAL, False, "UNPARSED", "ai_service",
                                   {"message_kind": "ANALYSIS", "aggregate_index": _gate["aggregate_index"],
                                    "excluded_reason": _gate["excluded_reason"]},
                                   "AI_NON_TRADE_ANALYSIS")
    if hydrated is not None and hydrated.get("leverage") is not None:
        # Raw leverage travels only with source evidence: the exact raw text
        # in the post, or a single value equal to the stated leverage. A
        # conflicting/unevidenced AI leverage is blocked and named, never
        # displayed over the source (local code labels/blocks only).
        from capitalguard.application.services.signal_text_facts import stated_leverage
        _raw_lev = str(hydrated["leverage"]).strip()
        _stated = stated_leverage(text)
        _evidenced = ((_stated is not None and _raw_lev.rstrip("xX×").strip() == _stated)
                      or ("x" in _raw_lev.lower() and re.search(
                          r"(?<![\w.])" + re.escape(_raw_lev) + r"(?![\w])",
                          str(text or ""), re.IGNORECASE) is not None))
        if not _evidenced:
            hydrated = dict(hydrated)
            del hydrated["leverage"]
            hydrated.setdefault("review_flags", []).append("LEVERAGE_NOT_IN_TEXT")
    if hydrated is not None and hydrated.get("order_type"):
        # Evidence-bound order type (reviewer HOLD 19722): the reading's
        # quoted evidence must occur in the ORIGINAL text and name exactly
        # the claimed type, via the same validator the single-truth path
        # uses. A well-formed but conflicting value (source MARKET, model
        # STOP_MARKET) is withheld and named — never corrected locally,
        # never carried into a valid reading or the historical stage; the
        # verified loop re-asks within its bound, else it stays held.
        from capitalguard.application.services.single_truth_extraction import (
            order_type_evidence_valid)
        if not order_type_evidence_valid(
                evidence_text if evidence_text is not None else text,
                hydrated["order_type"], hydrated.get("order_type_evidence") or ""):
            hydrated = dict(hydrated)
            del hydrated["order_type"]
            hydrated.pop("order_type_evidence", None)
            hydrated.setdefault("review_flags", []).append("ORDER_TYPE_NOT_STATED")
    if hydrated is not None and not retain_missing_stop:
        hydrated = _apply_unit_fix(text, hydrated)
    if hydrated is None:
        return failed("AI_UNUSABLE_DATA")
    market_pending = hydrated.get("entry") is None  # MARKET/ZONE with no number: consistency runs after the handler fills the candle price
    stop_missing = hydrated.get("stop_loss") is None
    partial_reasons = list(hydrated.get("partial_reasons") or [])
    # Consistency arithmetic needs a direction and priced targets; a partial
    # reading is kept named instead of being voided by the check.
    report = None if (market_pending or stop_missing or partial_reasons) else _consistency_report(consistency, hydrated)
    _unusable = {"SIDE_INVALID"}  # missing entry/stop/targets is a named partial, never a whole rejection
    if not market_pending and not stop_missing and not partial_reasons and (report is None or (not report.is_consistent and _unusable & set(report.errors))):
        return failed("AI_INCONSISTENT_DATA")   # a value that is not a number at all stays unread (D28b)
    _logic_flags = [] if (market_pending or stop_missing or report is None or report.is_consistent) else list(report.errors)
    _kind = str(hydrated.get("message_kind") or "").strip().upper()
    _chart_basis = hydrated.get("values_basis") == "CHART"
    _has_plan = bool(hydrated.get("entry") is not None or hydrated.get("stop_loss") is not None
                     or hydrated.get("targets"))
    _kind_conflict = _kind in {"UPDATE", "CLOSED_REPORT", "TARGET_HIT"} and _has_plan
    if _kind in {"ANALYSIS", "TEST", "SHOWCASE"} and not (_kind == "ANALYSIS" and _chart_basis):
        # Never staged, whatever numbers it contains (existing contract).
        # With no independent plan it is proven out of scope, excluded named;
        # with a plan the audit classification keeps it in the denominator.
        if _has_plan:
            return RoutingDecision(NON_SIGNAL, False, "UNPARSED", "ai_service", {},
                                   "AI_NON_TRADE_" + _kind)
        return RoutingDecision(NON_SIGNAL, False, "UNPARSED", "ai_service",
                               {"message_kind": _kind, "excluded_reason": "MESSAGE_KIND_" + _kind + "_NO_PLAN"},
                               "AI_NON_TRADE_" + _kind)
    if _kind in {"UPDATE", "CLOSED_REPORT", "TARGET_HIT"} and not _has_plan:
        # An update / closed report / target-hit claim with no plan is an
        # event about an earlier trade, never a new recommendation: not
        # staged, excluded by name (outside the denominator). Beside a plan
        # it stays a named kind/plan conflict for review below.
        return RoutingDecision(NON_SIGNAL, False, "UNPARSED", "ai_service",
                               {"message_kind": _kind,
                                "claim_kind": hydrated.get("claim_kind") or ("TARGET_HIT" if _kind == "TARGET_HIT" else None),
                                "excluded_reason": "MESSAGE_KIND_" + _kind + "_NO_PLAN"},
                               "AI_NON_TRADE_" + _kind)
    # Single record: the model's reading, as is. Nothing from the local reading is merged, compared or flagged;
    # only the facts of a closing post (exit price, reported result) are carried over.
    record = _carry_closing_facts(d, hydrated)
    if _kind == "ANALYSIS" and _chart_basis:
        record["inferred_from_chart"] = True  # owner: chart-based values are accepted as inferred with evidence, never as stated
    record.update(_mark_stated_splits(hydrated, text))
    if _logic_flags:
        # D28b (owner 63130801): a logic conflict (stop or target on the wrong side, targets out of order) never voids
        # the model's reading. It travels named; the simulator's own sanity rule decides whether a result exists.
        record["review_flags"] = sorted(set(list(record.get("review_flags") or []) + _logic_flags))
        record["needs_review"] = True
    if _kind_conflict:
        # UPDATE/CLOSED_REPORT beside a plan: passes through as before, with
        # the kind/plan conflict named for the audit denominator.
        record["partial_reasons"] = list(dict.fromkeys(partial_reasons + ["message_kind_plan_conflict"]))
        record["needs_review"] = True
    pending_errors = (["STOP_MISSING"] if stop_missing else []) + (["TARGETS_MISSING"] if not hydrated.get("targets") else []) + (["MARKET_ENTRY_PENDING"] if market_pending else []) + [r.upper() for r in partial_reasons] + _logic_flags
    record["financial_consistency"] = {"is_consistent": not pending_errors, "errors": pending_errors,
                                       "warnings": list(report.warnings) if report else []}
    return RoutingDecision(AI_PARSED, True, "PARTIAL" if pending_errors or _kind_conflict else "PARSED",
                           "ai_service", record,
                           "MESSAGE_KIND_PLAN_CONFLICT" if _kind_conflict else None)


def make_http_ai_call(url: str, user_id: int, timeout: float = 20.0, ai_only: bool = False, *, historical_study: bool = False,
                      direct_historical_text: bool = False) -> Callable[[str], Awaitable[dict]]:
    import httpx

    async def call(text: str) -> dict:
        try:
            async with httpx.AsyncClient() as client:
                payload = {"text": text, "user_id": user_id}
                if ai_only:
                    payload["ai_only"] = True  # ai-service skips its regex parser (measurement of AI understanding)
                if historical_study:
                    payload["historical_study"] = True
                if ai_only and direct_historical_text:
                    payload["direct_historical_text"] = True
                from capitalguard.application.services.ai_service_auth import ai_service_headers
                response = await client.post(url, json=payload, timeout=timeout, headers=ai_service_headers())
        except httpx.RequestError as exc:
            error = AiProviderError("transport")
            error.retryable = True
            raise error from None
        def _header_usage():
            # Measured provider usage of this failed send, when ai-service
            # reported it; absent/invalid stays None (unknown, not zero).
            try:
                import json as _json
                parsed = _json.loads(response.headers.get("x-provider-usage") or "")
                return parsed if isinstance(parsed, dict) else None
            except Exception:
                return None
        if response.status_code == 429:
            retry_after = None
            try:
                raw = response.headers.get("retry-after")
                if raw is not None and str(raw).strip():
                    retry_after = max(0.0, float(str(raw).strip()))
            except (TypeError, ValueError):
                retry_after = None
            raise AiRateLimitedError(retry_after, provider_usage=_header_usage()) from None
        if response.status_code >= 400:
            error = AiProviderError("http_error")
            error.retryable = response.status_code >= 500 or response.status_code == 408
            error.provider_usage = _header_usage()
            raise error
        try:
            body = response.json()
        except ValueError:
            error = AiProviderError("bad_json")
            error.retryable = False
            raise error from None
        if not isinstance(body, dict):
            error = AiProviderError("bad_json")
            error.retryable = False
            raise error
        return body

    return call


IMAGE_BUSY_CLASSES = frozenset({"AI_PROVIDER_UNAVAILABLE", "AI_PROVIDER_RATE_LIMITED"})

CHART_LEVELS = "CHART_LEVELS"  # success + empty signal data + levels-only reading; gated, lab review chats only


@dataclass(frozen=True)
class ImageDecision:
    outcome: str  # AI_PARSED (usable data returned), NON_SIGNAL, PROVIDER_FAILURE
    stage: bool
    image_result: Optional[dict]
    failure_class: Optional[str] = None
    # On PROVIDER_FAILURE only: distinct AI routes that read the image and answered "no complete signal" while the
    # rest were only busy (429/503). The retry queue uses it for the shortened honest verdict after enough tries.
    no_signal_routes: int = 0


async def route_image(
    image_call: Callable[[], Awaitable[dict]],
    deadline_seconds: float = 60.0,
    retry_delay: float = 4.0,
    chart_levels_allowed: bool = False,
) -> ImageDecision:
    """Classify one image parse BEFORE anything is staged. `image_call()` returns the service JSON (it never raises
    for service failures; failures carry an error_code). Whole-call deadline; cancellation propagates."""
    started = time.monotonic()
    first = await _route_image_once(image_call, deadline_seconds, chart_levels_allowed=chart_levels_allowed)
    if first.outcome == PROVIDER_FAILURE and first.failure_class in IMAGE_BUSY_CLASSES:
        # The free provider is intermittently busy (503/429): one more try after a short pause, inside the same
        # overall deadline. Any other failure, and any non-failure, is returned as is.
        remaining = deadline_seconds - (time.monotonic() - started) - retry_delay
        if remaining > 5:
            await asyncio.sleep(retry_delay)
            return await _route_image_once(image_call, remaining, chart_levels_allowed=chart_levels_allowed)
    return first


async def _route_image_once(
    image_call: Callable[[], Awaitable[dict]],
    deadline_seconds: float,
    chart_levels_allowed: bool = False,
) -> ImageDecision:
    try:
        reply = await asyncio.wait_for(image_call(), timeout=deadline_seconds)
    except AiProviderError as exc:
        return ImageDecision(PROVIDER_FAILURE, False, None, type(exc).__name__)
    except asyncio.TimeoutError:
        return ImageDecision(PROVIDER_FAILURE, False, None, "AI_DEADLINE")
    except Exception as exc:  # type only
        return ImageDecision(PROVIDER_FAILURE, False, None, type(exc).__name__)
    if not isinstance(reply, dict):
        return ImageDecision(PROVIDER_FAILURE, False, None, "BAD_REPLY")
    if reply.get("status") == "success":
        data = reply.get("data")
        if isinstance(data, dict):
            try:
                _plans = int(data.get("signal_count") or 1)
            except (TypeError, ValueError):
                _plans = 1
            if _plans >= 2:
                return ImageDecision(NON_SIGNAL, False, None, "AI_MULTIPLE_SIGNALS")
            from capitalguard.application.services.historical_channel_classification import aggregate_analysis_gate
            if aggregate_analysis_gate("", data) is not None:
                return ImageDecision(NON_SIGNAL, False, None, "AI_NON_TRADE_ANALYSIS")
        if isinstance(data, dict) and any(data.get(k) not in (None, "", [], {}) for k in ("asset", "side", "entry", "stop_loss", "targets")):
            return ImageDecision(AI_PARSED, True, reply)
        # Conditional technical analysis survives a successful chart-levels
        # pass (data=None, levels read): it is named for a review card
        # outside the lab too, never AI_NO_SIGNAL and never staged. The
        # chart_levels payload rides along for the card; lab permissions
        # are not widened (no CHART_LEVELS record outside allowed chats).
        if reply.get("error_code") == "non_trade_analysis" or isinstance(reply.get("analysis"), dict):
            return ImageDecision(NON_SIGNAL, False, reply, "AI_NON_TRADE_ANALYSIS")
        # A levels-only reading is never a trade signal. The gate is applied here, at the decision layer, before the
        # outcome exists (reviewer 2026-12-01): a chat outside the list gets today's exact NON_SIGNAL behavior and
        # the chart_levels payload never leaves routing.
        if chart_levels_allowed and isinstance(reply.get("chart_levels"), dict) and reply["chart_levels"].get("levels"):
            return ImageDecision(CHART_LEVELS, False, reply)
        return ImageDecision(NON_SIGNAL, False, None, "AI_NO_SIGNAL")
    code = reply.get("error_code")
    if code == "non_trade_analysis":
        # Conditional technical analysis: named for a review card, never staged.
        return ImageDecision(NON_SIGNAL, False, reply, "AI_NON_TRADE_ANALYSIS")
    if code == "malformed_output":
        return ImageDecision(NON_SIGNAL, False, None, "AI_MALFORMED_OUTPUT")
    if code in AI_FAILURE_ERROR_CODES:
        try:
            nsr = int(reply.get("no_signal_routes") or 0)
        except (TypeError, ValueError):
            nsr = 0
        return ImageDecision(PROVIDER_FAILURE, False, None, "AI_" + str(code).upper(), max(0, nsr))
    return ImageDecision(NON_SIGNAL, False, None, "AI_NO_SIGNAL")


READ_ATTEMPTS = 3
MIN_REREAD_SECONDS = 8.0


_SIDE_WORDS = ("short", "long", "buy", "sell", "شراء", "بيع")
_LEVEL_WORDS = ("entry", "stop", "target", "tp1", "tp", "sl", "cmp", "دخول", "وقف", "ايقاف", "إيقاف", "هدف", "الهدف", "اهداف", "أهداف")


def _plan_suspect(text: str) -> bool:
    """Classification only (never extraction): stated direction, a level word, at least three numbers."""
    import re as _re
    low = str(text or "").lower()
    def _word(words):
        return any(_re.search(r"(?<![a-z\u0600-\u06ff])" + _re.escape(w) + r"(?![a-z\u0600-\u06ff])", low) for w in words)
    return len(_re.findall(r"\d+(?:[.,]\d+)?", low)) >= 3 and _word(_SIDE_WORDS) and _word(_LEVEL_WORDS)


async def route_text_ai_first_verified(local, text, ai_call, consistency=None, deadline_seconds: float = AI_TOTAL_DEADLINE_SECONDS * 1.6,
                                       *, historical_study: bool = False, retain_missing_stop: bool = False):
    """Ask the AI, then check the reading against the post: every decimal price written in the post must be carried by
    the record. A reading that left one out is asked again (up to READ_ATTEMPTS); the fullest reading is kept. Returns
    (decision, unread) where `unread` lists the numbers still not carried (empty when the reading is complete).
    Generic check, no per-format rules (owner 50767844). Failures and no-signal answers are returned as they are."""
    from capitalguard.application.services.historical_reading_completeness import unread_numbers

    # No market-word template judges whether a reading "carried the market":
    # the AI reading's market is the record, an absent market stays absent,
    # and best-reading choice / loop-breaking below depend only on the
    # reading contract (unread numbers, carry issues, stop presence).
    import time as _time

    best, best_unread, best_carry = None, None, None
    ask_text = text
    started = _time.monotonic()
    for attempt_no in range(READ_ATTEMPTS):
        remaining = deadline_seconds - (_time.monotonic() - started)
        if attempt_no and remaining < MIN_REREAD_SECONDS:
            break  # one shared overall deadline: no new attempt without time to finish it
        decision = await route_text_ai_first(local, ask_text, ai_call, consistency=consistency, deadline_seconds=max(remaining, 1.0),
                                             evidence_text=text,
                                             **({"historical_study": True} if historical_study else {}),
                                             **({"retain_missing_stop": True} if retain_missing_stop else {}))
        if decision.outcome != AI_PARSED:
            if best is None or best.outcome != AI_PARSED:
                best, best_unread, best_carry = decision, [], []
            if getattr(decision, "failure_class", None) == "AI_UNUSABLE_DATA":
                continue  # the model answered but left a required field empty (stop, targets): ask again
            if getattr(decision, "failure_class", None) in ("AI_NO_SIGNAL", "AI_NO_SIGNAL_SUSPECT") and _plan_suspect(text):
                continue  # plan vocabulary + numbers but "no signal": suspect verdict, ask again before refusing
            break  # failure or no-signal: the retry queue and the sweeper own the next attempt
        unread = unread_numbers(text, decision.data)
        # Written shares / entry weights / entry levels the reading did not
        # carry are percentages and legs, which unread_numbers deliberately
        # skips: the evidence gate flags them (never fills them locally), and
        # that flag re-asks the AI within the same attempt budget. A reading
        # that carries them complete is preferred over one that does not.
        from capitalguard.application.services.historical_structured_review import source_review as _sr
        _carry_issues = [code for code, _f in _sr({"final_reading": decision.data}, text)["issues"]
                         if code in {"SHARES_NOT_CARRIED", "MULTI_ENTRY",
                                     "ENTRY_WEIGHTS_UNRESOLVED", "ENTRY_WEIGHTS_INVALID"}]
        # A labelled order_type selector the reading dropped is the same
        # carry failure (live 2026-12-31: both literal samples stayed
        # «غير مذكور في النص» — this path's prompt schema carried no
        # order_type field and its re-ask never checked the drop, so the
        # single-truth ORDER_TYPE_DROPPED gate never ran here). The gate
        # only re-asks the AI quoting the author's exact selector words;
        # it never writes the value into the reading.
        from capitalguard.application.services.single_truth_extraction import (
            labelled_order_selector as _selector_of)
        _selector = None if decision.data.get("order_type") else _selector_of(text)
        if _selector:
            _carry_issues.append("ORDER_TYPE_DROPPED")
        elif "ORDER_TYPE_NOT_STATED" in (decision.data.get("review_flags") or []):
            # Claimed type failed evidence binding and no labelled selector
            # names one: re-ask for exact quoted words or null, bounded.
            _carry_issues.append("ORDER_TYPE_NOT_STATED")
        # Carry issues drive the re-ask and the choice of best reading, but
        # they are not unread numbers and never enter that stored list.
        if (best is None or best.outcome != AI_PARSED
                or (decision.data.get("stop_loss") is not None,
                    -len(unread), -len(_carry_issues)) >
                   (best.data.get("stop_loss") is not None,
                    -len(best_unread or []), -len(best_carry or []))):
            best, best_unread, best_carry = decision, unread, _carry_issues
        if not unread and not _carry_issues and decision.data.get("stop_loss") is not None:
            break
        if _carry_issues:
            # Targeted re-ask: the evidence gate proved written shares or
            # entry weights exist but the reading did not carry them. The
            # note names the missing fields only (no values, no percents):
            # the AI still reads and interprets; nothing is filled locally.
            ask_text = text + (
                (f"\n\nReader note: this post states the labelled selector "
                 f"'{_selector}'; return \"order_type\" as that stated type "
                 f"(the type word written after the selector sign, exactly "
                 f"as in '{_selector}') with \"order_type_evidence\" quoting "
                 f"'{_selector}' verbatim — never null, never drop it, and "
                 f"never return a different type than the quoted words name."
                 if _selector else
                 "\n\nReader note: your \"order_type\" was not bound to the "
                 "post: return it only with \"order_type_evidence\" quoting "
                 "the exact words in the post naming that same type, "
                 "otherwise return \"order_type\" null."
                 if "ORDER_TYPE_NOT_STATED" in _carry_issues else "")
                + ("" if set(_carry_issues) <= {"ORDER_TYPE_DROPPED", "ORDER_TYPE_NOT_STATED"} else
                   "\n\nReader note: this post states a close share for its "
                "targets and/or a weight for its entry levels. Return "
                "close_percent for every target and weight_pct for every "
                "entry level exactly as written, returning targets as "
                "objects {\"price\": number, \"close_percent\": number-or-null} "
                "(never plain numbers, or the written share is lost), "
                "expanding a shared "
                "each-share to every target. A written close/exit share on "
                "a target row stays its close_percent even when the price "
                "is struck through. But a percent that states the price "
                "move from entry to that target (gain/return/risk/result, "
                "signed or not, even if such percents sum to 100) is not "
                "a close share: never return it as close_percent, and "
                "leave a share the post does not state as a close/exit "
                "portion unknown (null) instead of filling it."))
    return best, list(best_unread or [])
