"""Compare a forwarded scalar publication's existing reader output to its authorized record.

No parser, market replay, recommendations, receipts or outcomes are written here.
Only field verdicts leave this boundary, not the registered record's values.
"""
from decimal import Decimal, InvalidOperation

from capitalguard.application.services.extraction_contract import EXTRACTED, METHOD_AI, build_contract
from capitalguard.application.services.historical_ai_first_adapter import stated_market
from capitalguard.application.services.historical_structured_review import source_review


def _num(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = Decimal(str(value).replace(",", ""))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return parsed if parsed.is_finite() else None


def _word(value):
    return str(value).strip().upper() if value not in (None, "") else None


def system_test_reading(reading, record):
    # The alternate existing reader carries allocation provenance in its stored levels rather than pct_observed.
    if (record or {}).get("mode") != "SINGLE_TRUTH":
        return reading
    targets = reading.get("targets") or []
    levels = ((record or {}).get("reading") or {}).get("target_levels") or []
    if len(targets) != len(levels):
        return reading
    marked = []
    for target, level in zip(targets, levels):
        pct = _num(level.get("pct"))
        price = _num(level.get("price"))
        stated = pct is not None and pct == _num(target.get("close_percent"))
        marked.append({**target, "pct_observed": stated and price is not None and price == _num(target.get("price"))})
    return {**reading, "targets": marked}


def compare_system_publication(raw_text, reading, recommendation, *, extraction=None):
    # The same contract that guards historical intake, never a second extraction.
    fields = (extraction or build_contract(raw_text, reading, method=METHOD_AI)).get("fields") or {}
    structure = source_review({"final_reading": reading}, raw_text)
    stated = stated_market(raw_text)
    results = []

    def add(field, observed, saved, verified, *, index=None, normalize=_num):
        observed, saved = normalize(observed), normalize(saved)
        outcome = ("UNAVAILABLE" if observed is None or saved is None else
                   "DIFFERENT" if observed != saved else "MATCH" if verified else "UNVERIFIED")
        results.append((field, index, outcome))

    for field in ("asset", "side", "entry", "stop_loss"):
        add(field, reading.get(field), getattr(recommendation, field), (fields.get(field) or {}).get("status") == EXTRACTED,
            normalize=_word if field in {"asset", "side"} else _num)
    add("market", stated, recommendation.market, stated is not None, normalize=_word)
    if reading.get("leverage") is not None or recommendation.leverage_x is not None:
        from capitalguard.interfaces.telegram.leverage_text import extract_leverage
        add("leverage", reading.get("leverage"), recommendation.leverage_x,
            _num(extract_leverage(raw_text)) == _num(reading.get("leverage")))
    observed_targets = reading.get("targets") or []
    saved_targets = recommendation.targets or []
    target_count = max(len(observed_targets), len(saved_targets))
    add("target_count", len(observed_targets), len(saved_targets), bool(target_count))
    target_fields = fields.get("targets") or []
    for i in range(min(target_count, 12)):
        observed = observed_targets[i] if i < len(observed_targets) and isinstance(observed_targets[i], dict) else {}
        saved = saved_targets[i] if i < len(saved_targets) and isinstance(saved_targets[i], dict) else {}
        observed_contract = target_fields[i] if i < len(target_fields) else {}
        add("target_price", observed.get("price"), saved.get("price"),
            (observed_contract.get("price") or {}).get("status") == EXTRACTED, index=i + 1)
        add("target_share", observed.get("close_percent") if observed.get("pct_observed") else None,
            saved.get("close_percent"), structure["explicit_target_shares_matched"], index=i + 1)
    return {"rows": results, "truncated": target_count > 12,
            "complete": 0 < target_count <= 12 and not structure["issues"] and all(r[2] == "MATCH" for r in results),
            "market": stated, "structured_review": structure}
