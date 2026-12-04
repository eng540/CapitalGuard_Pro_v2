"""Explicit routing contract for historical-intake TEXT: local parser first, AI service only when local is not PARSED.

Outcomes are separate on purpose:
- LOCAL_PARSED          local parser produced a complete consistent signal; AI is not called.
- AI_PARSED             local was not PARSED; the AI service returned a complete, consistent signal.
- LOCAL_KEPT            local was PARTIAL with at least one real price field (entry, stop or target); AI said not-a-signal, returned unusable data or failed; the partial is staged
                        for review as before (nothing is invented).
- NON_SIGNAL            local was UNPARSED and the AI service (or local alone, when AI is not configured) found no
                        signal. Nothing is staged.
- PROVIDER_FAILURE      local was UNPARSED and the AI service failed (transport, HTTP error, unreadable or unusable
                        reply). Nothing is staged. Never reported as "not a signal".
Provider text is never returned, logged or stored; only the failure class is.
"""
from __future__ import annotations

import asyncio
import time
import math
import os
import re
from collections import Counter
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Awaitable, Callable, Optional

from capitalguard.application.services.financial_consistency_service import FinancialConsistencyService

LOCAL_PARSED = "LOCAL_PARSED"
AI_PARSED = "AI_PARSED"
LOCAL_KEPT = "LOCAL_KEPT"
NON_SIGNAL = "NON_SIGNAL"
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
    # On AI_LOCAL_CONFLICT only: the model's hydrated candidate (values only, never provider text) and the names
    # of the locally observed fields it disagrees with, so review keeps both readings with provenance.
    ai_candidate: Optional[dict[str, Any]] = None
    conflicts: tuple[str, ...] = ()


def _dec(value: Any) -> Optional[Decimal]:
    if value is None or isinstance(value, bool):
        return None
    try:
        d = Decimal(str(value).replace(",", "").strip())
    except (InvalidOperation, ValueError):
        return None
    return d if d.is_finite() and d > 0 else None


def _hydrate(raw: Any) -> Optional[dict[str, Any]]:
    if not isinstance(raw, dict):
        return None
    asset = raw.get("asset")
    side = str(raw.get("side") or "").upper()
    entry, stop = _dec(raw.get("entry")), _dec(raw.get("stop_loss"))
    entry_kind = str(raw.get("entry_kind") or "").strip().upper()
    # The model decides (register D04): entry_kind MARKET/ZONE with no number is an entry at the post-time candle
    # price; the handler fetches and fills it. Any other kind without a price is unusable.
    market_pending = entry is None and entry_kind in {"MARKET", "ZONE"}
    targets = []
    for t in raw.get("targets") or []:
        if not isinstance(t, dict):
            return None
        price = _dec(t.get("price"))
        if price is None:
            return None
        try:
            pct = float(t.get("close_percent") or 0.0)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(pct):  # NaN/inf close_percent would crash or fool the consistency arithmetic
            return None
        targets.append({"price": price, "close_percent": pct})
    if not (isinstance(asset, str) and asset.strip()) or side not in {"LONG", "SHORT"} or (entry is None and not market_pending) or stop is None or not targets:
        return None
    asset = asset.strip().upper().replace("/", "").replace("-", "").replace(" ", "")
    if asset.endswith("USTD") and not asset.endswith("USDT"):
        asset = asset[:-4] + "USDT"   # the common USTD typo (CKB/USTD) is the USDT pair
    elif asset.endswith("USD") and not asset.endswith(("USDT", "USDC")):
        asset = asset[:-3] + "USDT"   # XRP/USD and XRP USD both mean the USDT pair in this system
    elif not asset.endswith(("USDT", "USDC")):
        asset += "USDT"   # a bare base (XRP) is the USDT pair; the contract still matches the written base in the text
    out = {"asset": asset, "side": side, "entry": entry, "stop_loss": stop, "targets": targets}
    high = _dec(raw.get("entry_high")) if raw.get("entry_high") not in (None, "") else None
    if high is not None and high > 0 and high != entry:
        out["entry_high"] = high  # second entry of the same post = entry range (owner 50771990, option 1)
    from capitalguard.application.services.stop_close_evidence import normalize_stop_close
    close_tf = normalize_stop_close(raw.get("stop_close"))
    if close_tf:
        out["stop_close"] = close_tf  # verified against the post text by the gate; never used unverified
    for _k, _allowed in (("message_kind", {"SIGNAL", "ANALYSIS", "UPDATE", "CLOSED_REPORT", "TEST", "SHOWCASE"}),
                         ("entry_kind", {"MARKET", "LIMIT", "ZONE", "LADDER"}),
                         ("event_kind", {"INITIAL", "LIVE_UPDATE", "TARGET_HIT", "CLOSED"})):
        _v = str(raw.get(_k) or "").strip().upper()
        if _v in _allowed:
            out[_k] = _v  # carried and stored only: step 0 of the model-decides plan, no behaviour reads it yet
    return out


def unit_fix_on() -> bool:
    """Engine-side K/الف and scale expansion of the AI reading. Default OFF until the owner enables it."""
    return os.getenv("HISTORICAL_UNIT_EXPANSION", "").strip().lower() in {"1", "on", "true", "yes"}


def _apply_unit_fix(text: str, hydrated: dict) -> dict:
    if not unit_fix_on():
        return hydrated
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


# Owner order 2026-12-02 (Telegram 50594998): the local rules reader is permanently stopped. A constant, not a setting:
# no environment value can turn it back on. AI failure is retried, never answered by the rules reader.
LOCAL_READER_ENABLED = False


class _NoLocalReading:
    parse_status = "UNPARSED"
    parser_path = "none"
    confidence_score = 0
    data: dict = {}
    errors: tuple = ()


NO_LOCAL = _NoLocalReading()


def local_authority_on() -> bool:
    """The local (rule-based) reading is frozen by default: the AI reading is the single record (owner decision
    2026-12-02). Setting HISTORICAL_LOCAL_AUTHORITY=1 restores the previous behaviour (local fills gaps, conflicts
    are flagged, local is the fallback). Unset = off. Read in code only; no deployment setting is needed to keep it off."""
    return os.getenv("HISTORICAL_LOCAL_AUTHORITY", "").strip().lower() in {"1", "on", "true", "yes"}


_CARRY_KEYS = ("exit_price", "reported_pnl_pct")   # facts of a closing post, not a reading of a recommendation
_PCT_IN_TEXT = re.compile(r"(?<![\w.])([0-9]+(?:\.[0-9]+)?)\s*%")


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
    """The AI's close_percent set is marked `pct_observed` only when it is a complete set (sums to 100, not the trivial
    0..0/100 default) and every non-zero value is printed as N% in the message. Otherwise the set stays an AI default and
    no consumer treats it as a stated split. The model reports, code verifies."""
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
    if not all(math.isfinite(v) for v in vals):   # None / NaN = not stated
        for t in targets:
            t["pct_observed"] = False
        return {**hydrated, "targets": targets}
    printed = Counter(float(m.group(1)) for m in _PCT_IN_TEXT.finditer(str(text or "")))
    trivial = all(v == 0.0 for v in vals[:-1]) and vals[-1] == 100.0
    stated = False
    if not trivial and abs(sum(vals) - 100.0) < 1e-9:
        need = Counter(v for v in vals if v > 0)
        stated = all(printed[v] >= n for v, n in need.items())
    if not stated:
        printed_split = _splits_printed_beside_targets(targets, text)
        if printed_split is not None:
            for t, v in zip(targets, printed_split):
                t["close_percent"] = v
            stated = True
    for t in targets:
        t["pct_observed"] = stated
    return {**hydrated, "targets": targets}


_NUM_TOKEN = re.compile(r"(?<![\w.])([0-9][0-9,]*(?:\.[0-9]+)?)(?![\w.]*\d)")
_UNSIGNED_PCT_AFTER = re.compile(r"(?<![\w.+\-])([0-9]+(?:\.[0-9]+)?)\s*%")


def _splits_printed_beside_targets(targets: list, text: str) -> Optional[list]:
    """The model reported no usable split (the text route returns plain target prices). Code reads the split the
    post itself prints: for each target price, the one unsigned N% printed AFTER that price on the same line, e.g.
    "TP2: 0.145 (20%)". Accepted only as a complete set: every target found exactly once, values sum to 100, not the
    trivial 0..0/100 default. Anything else returns None and the card keeps saying the split is not stated."""
    try:
        prices = [Decimal(str(t.get("price"))) for t in targets]
    except (InvalidOperation, TypeError, ValueError):
        return None
    if len(prices) < 2 or len(set(prices)) != len(prices):
        return None
    found: list = []
    for price in prices:
        hits = []
        for line in str(text or "").splitlines():
            for m in _NUM_TOKEN.finditer(line):
                token = _dec(m.group(1).replace(",", ""))
                if token is None or token != price:
                    continue
                tail = line[m.end():]
                pcts = _UNSIGNED_PCT_AFTER.findall(tail)
                if pcts:
                    # "TP1: 93,100 (0.1%) 50%": a gain in brackets, then the share. The share is the last one printed;
                    # the complete-set check (sum 100) rejects any misreading.
                    hits.append(float(pcts[-1]))
        if len(hits) != 1:
            return None
        found.append(hits[0])
    if abs(sum(found) - 100.0) > 1e-9 or (all(v == 0.0 for v in found[:-1]) and found[-1] == 100.0):
        return None
    return found


def _observed_conflicts(local_data: dict[str, Any], hydrated: dict[str, Any]) -> list:
    """Fields where a value the local parser actually observed disagrees with the model's reading. Only observed
    fields are compared (a missing local field is a gap to fill, not a conflict). Asset/side identity is checked
    for any staged local so numbers from different instruments or directions never merge silently. Target
    allocation (close_percent) is compared per target price only where the parser/source marked it observed
    (pct_observed); an absent marker means unknown provenance, which is never presumed a safe default — it is
    treated as observed and conflict-protected."""
    fields: list = []
    local_asset = str(local_data.get("asset") or "").upper()
    local_side = str(local_data.get("side") or "").upper()
    if local_asset and local_asset != hydrated["asset"]:
        fields.append("asset")
    if local_side and local_side != hydrated["side"]:
        fields.append("side")
    local_entry = _dec(local_data.get("entry"))
    if local_entry is not None and local_entry != hydrated["entry"]:
        fields.append("entry")
    local_stop = _dec(local_data.get("stop_loss"))
    if local_stop is not None and local_stop != hydrated["stop_loss"]:
        fields.append("stop_loss")
    local_targets: list = []
    for t in (local_data.get("targets") or []):
        if isinstance(t, dict):
            price = _dec(t.get("price"))
            try:
                pct = float(t.get("close_percent") or 0.0)
            except (TypeError, ValueError):
                pct = None
            observed = bool(t.get("pct_observed", True))
        else:
            price, pct, observed = _dec(t), None, False
        local_targets.append((price, pct, observed))
    ai_by_price = {t["price"]: t for t in hydrated["targets"]}
    if any(price is not None and price not in ai_by_price for price, _, _ in local_targets):
        fields.append("targets")
    # Allocation changes real financial outcomes: a differing observed close_percent is a reviewable conflict.
    for price, pct, observed in local_targets:
        if price is None or pct is None or not observed:
            continue
        ai_t = ai_by_price.get(price)
        if ai_t is not None and float(ai_t["close_percent"]) != pct:
            fields.append("close_percent")
            break
    if "close_percent" not in fields and _unbound_allocation_conflict(local_data, local_targets, hydrated):
        fields.append("close_percent_unbound")
    return fields


def _unbound_allocation_conflict(local_data: dict[str, Any], local_targets: list, hydrated: dict[str, Any]) -> bool:
    """Bare "30%" in the source is evidence the parser cannot bind to a target. When the source carries such
    tokens, a model allocation on an unobserved target is accepted only if the source states it: each
    allocation (zero included) must equal a bare token, except a final-remainder allocation (100 minus the others) when every
    other allocation is source-stated. Anything else is a reviewable conflict, never a silent fill. Plain
    comparison against source tokens: the model reports, code verifies."""
    raw = local_data.get("unbound_pct_tokens")
    if not raw:
        return False
    try:
        tokens = [float(x) for x in raw]
    except (TypeError, ValueError):
        return True  # unreadable provenance is protected, never presumed safe
    if not any(price is not None and not observed for price, _, observed in local_targets):
        return False
    allocs = [float(t["close_percent"]) for t in hydrated["targets"]]
    # Tokens are consumed as a MULTISET: each source token can state at most one allocation, so a duplicated
    # model value cannot reuse a single token and a dropped token cannot hide.
    remaining = Counter(tokens)
    unmatched: list[int] = []
    for index, alloc in enumerate(allocs):
        if remaining[alloc] > 0:
            remaining[alloc] -= 1
        else:
            unmatched.append(index)
    if not unmatched:
        return False
    # At most one allocation may lack a source token, and only as the exact final-remainder of the position.
    if len(unmatched) == 1 and unmatched[0] == len(allocs) - 1:
        matched_sum = sum(a for i, a in enumerate(allocs) if i != unmatched[0])
        if abs(matched_sum + allocs[unmatched[0]] - 100.0) < 1e-9:
            return False
    return True


async def route_text(
    local: Any,
    text: str,
    ai_call: Optional[Callable[[str], Awaitable[dict]]],
    consistency: FinancialConsistencyService | None = None,
    deadline_seconds: float = AI_TOTAL_DEADLINE_SECONDS,
) -> RoutingDecision:
    """`local` is a HistoricalParseResult. `ai_call(text)` returns the service JSON or raises AiProviderError."""
    if local.parse_status == "PARSED":
        return RoutingDecision(LOCAL_PARSED, True, "PARSED", local.parser_path, local.data)
    # PARTIAL is kept for review only when a real price field was found. An asset-like word plus a side word with no
    # entry, stop or target (for example "TEST ... LONG") is noise, not a partial signal.
    d = local.data or {}
    keep = local.parse_status != "UNPARSED" and (d.get("entry") is not None or d.get("stop_loss") is not None or bool(d.get("targets")))

    def fallback(failure: Optional[str], provider_failed: bool) -> RoutingDecision:
        if keep:
            return RoutingDecision(LOCAL_KEPT, True, local.parse_status, local.parser_path, local.data, failure)
        return RoutingDecision(PROVIDER_FAILURE if provider_failed else NON_SIGNAL, False, "UNPARSED", local.parser_path, local.data, failure)

    if ai_call is None:
        return fallback("AI_NOT_CONFIGURED", False)
    try:
        reply = await asyncio.wait_for(ai_call(text), timeout=deadline_seconds)
    except AiProviderError as exc:
        return fallback(type(exc).__name__, True)
    except asyncio.TimeoutError:
        return fallback("AI_DEADLINE", True)
    if not isinstance(reply, dict):
        return fallback("BAD_REPLY", True)
    if reply.get("status") != "success" or not reply.get("data"):
        if reply.get("error_code") == "malformed_output":
            return fallback("AI_MALFORMED_OUTPUT", False)
        if reply.get("error_code") in AI_FAILURE_ERROR_CODES:
            return fallback("AI_" + str(reply.get("error_code")).upper(), True)
        return fallback("AI_NO_SIGNAL", False)
    hydrated = _hydrate(reply.get("data"))
    if hydrated is not None:
        hydrated = _apply_unit_fix(text, hydrated)
    if hydrated is None:
        return fallback("AI_UNUSABLE_DATA", True)
    report = _consistency_report(consistency, hydrated)
    if report is None or not report.is_consistent:
        return fallback("AI_INCONSISTENT_DATA", True)
    merged = dict(local.data)
    merged.update(hydrated)
    merged["financial_consistency"] = {"is_consistent": True, "errors": [], "warnings": list(report.warnings)}
    return RoutingDecision(AI_PARSED, True, "PARSED", "ai_service", merged)


async def route_text_ai_first(
    local: Any,
    text: str,
    ai_call: Optional[Callable[[str], Awaitable[dict]]],
    consistency: FinancialConsistencyService | None = None,
    deadline_seconds: float = AI_TOTAL_DEADLINE_SECONDS,
) -> RoutingDecision:
    """AI-primary routing for historical-intake TEXT (owner direction 2026-11-30: AI first for understanding,
    deterministic engines validate, rules are the fallback). `local` is still computed first: it validates and
    backstops the model, it never gates whether the model is consulted.

    Order:
    1. `ai_call` is None (AI not configured) -> legacy local-first `route_text` semantics, unchanged.
    2. AI success + hydrated + financially consistent -> AI_PARSED; the model fills gaps in the local reading.
       Any disagreement on a field the local parser actually observed (asset/side identity, entry, stop or
       target prices, or a source-observed target allocation marked pct_observed, for any staged local) is a
       CONFLICT, never a silent override:
       the local result is staged for review with failure_class AI_LOCAL_CONFLICT, the conflicting fields are
       named in `conflicts`, and the model's full candidate reading is retained in `ai_candidate`.
    3. AI explicit no-signal -> a local result with any real price field is still staged for review
       (failure_class AI_NO_SIGNAL_LOCAL_PARSED / AI_NO_SIGNAL); with nothing local, NON_SIGNAL.
    4. AI failure (transport, deadline, unreadable/unusable/inconsistent reply) -> deterministic fallback: the
       complete or partial local result is staged with the failure class recorded; with nothing local,
       PROVIDER_FAILURE. A provider failure is never reported as "not a signal".
    Provider text is never returned, logged or stored; only the failure class is.
    """
    if ai_call is None:
        return await route_text(local, text, None, consistency=consistency, deadline_seconds=deadline_seconds)

    d = local.data or {}
    local_complete = local.parse_status == "PARSED"
    has_prices = d.get("entry") is not None or d.get("stop_loss") is not None or bool(d.get("targets"))
    local_keeper = local_complete or (local.parse_status != "UNPARSED" and has_prices)

    authority_local = local_authority_on()

    def keep_local(failure: str, ai_answered: bool = False) -> Optional[RoutingDecision]:
        # Stage the deterministic local result for review; never drop it silently on the model's word.
        # Single-record mode: the local reading is used ONLY as a labelled fallback when the AI failed to produce a
        # result (failure_class names the cause, outcome LOCAL_*). When the AI answered (no signal), local never overrides.
        if not authority_local and ai_answered:
            return None
        if not LOCAL_READER_ENABLED:
            return None  # owner order 50594998: the local rules reader never produces a decision; AI failure = waiting for the reading
        if local_complete:
            return RoutingDecision(LOCAL_PARSED, True, "PARSED", local.parser_path, local.data, failure)
        if local_keeper:
            return RoutingDecision(LOCAL_KEPT, True, local.parse_status, local.parser_path, local.data, failure)
        return None

    def failed(failure: str) -> RoutingDecision:
        kept = keep_local(failure)
        if kept is not None:
            return kept
        return RoutingDecision(PROVIDER_FAILURE, False, "UNPARSED", local.parser_path, local.data, failure)

    try:
        reply = await asyncio.wait_for(ai_call(text), timeout=deadline_seconds)
    except AiProviderError as exc:
        return failed(type(exc).__name__)
    except asyncio.TimeoutError:
        return failed("AI_DEADLINE")
    if not isinstance(reply, dict):
        return failed("BAD_REPLY")
    if reply.get("status") != "success" or not reply.get("data"):
        if reply.get("error_code") == "malformed_output":
            kept = keep_local("AI_MALFORMED_OUTPUT")  # the AI failed to produce a result: labelled local fallback
            if kept is not None:
                return kept
            return RoutingDecision(NON_SIGNAL, False, "UNPARSED", local.parser_path, local.data if authority_local else {}, "AI_MALFORMED_OUTPUT")
        code = str(reply.get("error_code") or "").strip().lower()
        # ai-service contract (tests/test_ai_service_error_contract.py): a "no recognisable signal" answer is
        # status=error with NO error_code (or error_code=no_signal); every real failure carries a code.
        answered_no_signal = (reply.get("status") == "success" and not reply.get("data")) or code == "no_signal" \
            or (reply.get("status") == "error" and not code and reply.get("parser_path_used") == "failed")
        if not answered_no_signal:
            # Anything that is not an explicit "no signal" answer (known or unknown code, or no code) is an AI failure.
            return failed("AI_" + (code.upper() if code and code.replace("_", "").isalnum() and len(code) <= 40 else "UNKNOWN_ERROR"))
        kept = keep_local("AI_NO_SIGNAL_LOCAL_PARSED" if local_complete else "AI_NO_SIGNAL", ai_answered=True)
        if kept is not None:
            return kept
        return RoutingDecision(NON_SIGNAL, False, "UNPARSED", local.parser_path, local.data if authority_local else {}, "AI_NO_SIGNAL")
    hydrated = _hydrate(reply.get("data"))
    if hydrated is not None:
        hydrated = _apply_unit_fix(text, hydrated)
    if hydrated is None:
        return failed("AI_UNUSABLE_DATA")
    market_pending = hydrated.get("entry") is None  # MARKET/ZONE with no number: consistency runs after the handler fills the candle price
    report = None if market_pending else _consistency_report(consistency, hydrated)
    if not market_pending and (report is None or not report.is_consistent):
        return failed("AI_INCONSISTENT_DATA")
    _kind = str(hydrated.get("message_kind") or "").strip().upper()
    if _kind in {"ANALYSIS", "TEST", "SHOWCASE"}:
        # The model read the whole post as commentary / a test / a showcase, not a trade plan (owner 59996907 plan,
        # step c): never staged, never simulated, whatever numbers the post contains.
        return RoutingDecision(NON_SIGNAL, False, "UNPARSED", "ai_service", {}, "AI_NON_TRADE_" + _kind)
    if not authority_local:
        # Single record: the model's reading, as is. Nothing from the local reading is merged, compared or flagged;
        # only the facts of a closing post (exit price, reported result) are carried over.
        record = _carry_closing_facts(d, hydrated)
        record.update(_mark_stated_splits(hydrated, text))
        record["financial_consistency"] = {"is_consistent": not market_pending, "errors": ["MARKET_ENTRY_PENDING"] if market_pending else [], "warnings": [] if market_pending else list(report.warnings)}
        return RoutingDecision(AI_PARSED, True, "PARSED", "ai_service", record)
    if local_complete or local_keeper:
        conflict_fields = _observed_conflicts(d, hydrated)
        if conflict_fields:
            # The model may never silently override a deterministic observation: stage the local reading and keep
            # the model's candidate values with provenance for review.
            return RoutingDecision(
                LOCAL_KEPT, True, local.parse_status, local.parser_path, local.data, "AI_LOCAL_CONFLICT",
                ai_candidate=hydrated, conflicts=tuple(conflict_fields),
            )
    # No observed-field disagreement: the model fills the gaps; overlapping keys agree by construction.
    merged = dict(local.data)
    merged.update(hydrated)
    merged["financial_consistency"] = {"is_consistent": True, "errors": [], "warnings": list(report.warnings)}
    return RoutingDecision(AI_PARSED, True, "PARSED", "ai_service", merged)


def make_http_ai_call(url: str, user_id: int, timeout: float = 20.0, ai_only: bool = False) -> Callable[[str], Awaitable[dict]]:
    import httpx

    async def call(text: str) -> dict:
        try:
            async with httpx.AsyncClient() as client:
                payload = {"text": text, "user_id": user_id}
                if ai_only:
                    payload["ai_only"] = True  # ai-service skips its regex parser (measurement of AI understanding)
                response = await client.post(url, json=payload, timeout=timeout)
        except httpx.RequestError as exc:
            raise AiProviderError("transport") from None
        if response.status_code >= 400:
            raise AiProviderError("http_error")
        try:
            body = response.json()
        except ValueError:
            raise AiProviderError("bad_json") from None
        if not isinstance(body, dict):
            raise AiProviderError("bad_json")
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
        if isinstance(data, dict) and any(data.get(k) not in (None, "", [], {}) for k in ("asset", "side", "entry", "stop_loss", "targets")):
            return ImageDecision(AI_PARSED, True, reply)
        # A levels-only reading is never a trade signal. The gate is applied here, at the decision layer, before the
        # outcome exists (reviewer 2026-12-01): a chat outside the list gets today's exact NON_SIGNAL behavior and
        # the chart_levels payload never leaves routing.
        if chart_levels_allowed and isinstance(reply.get("chart_levels"), dict) and reply["chart_levels"].get("levels"):
            return ImageDecision(CHART_LEVELS, False, reply)
        return ImageDecision(NON_SIGNAL, False, None, "AI_NO_SIGNAL")
    code = reply.get("error_code")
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


async def route_text_ai_first_verified(local, text, ai_call, consistency=None, deadline_seconds: float = AI_TOTAL_DEADLINE_SECONDS * 1.6):
    """Ask the AI, then check the reading against the post: every decimal price written in the post must be carried by
    the record. A reading that left one out is asked again (up to READ_ATTEMPTS); the fullest reading is kept. Returns
    (decision, unread) where `unread` lists the numbers still not carried (empty when the reading is complete).
    Generic check, no per-format rules (owner 50767844). Failures and no-signal answers are returned as they are."""
    from capitalguard.application.services.historical_reading_completeness import unread_numbers

    import time as _time

    best, best_unread = None, None
    started = _time.monotonic()
    for attempt_no in range(READ_ATTEMPTS):
        remaining = deadline_seconds - (_time.monotonic() - started)
        if attempt_no and remaining < MIN_REREAD_SECONDS:
            break  # one shared overall deadline: no new attempt without time to finish it
        decision = await route_text_ai_first(local, text, ai_call, consistency=consistency, deadline_seconds=max(remaining, 1.0))
        if decision.outcome != AI_PARSED:
            if best is None or best.outcome != AI_PARSED:
                best, best_unread = decision, []
            if getattr(decision, "failure_class", None) == "AI_UNUSABLE_DATA":
                continue  # the model answered but left a required field empty (stop, targets): ask again
            break  # failure or no-signal: the retry queue and the sweeper own the next attempt
        unread = unread_numbers(text, decision.data)
        if best is None or best.outcome != AI_PARSED or len(unread) < len(best_unread):
            best, best_unread = decision, unread
        if not unread:
            break
    return best, list(best_unread or [])
