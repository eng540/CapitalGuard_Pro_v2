"""Read-only comparison of stored real trade cards with the candle hit logic. No database, no sends."""
from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from capitalguard.application.services.historical_market_replay_service import HistoricalMarketReplayService as _R

logger = logging.getLogger(__name__)
MARGIN = timedelta(minutes=15)
MAX_1M_MINUTES = 1400


@dataclass(frozen=True)
class Stated:
    final: str          # STOP | OTHER
    tps_hit: int


@dataclass(frozen=True)
class Engine:
    final: str          # STOP | NONE | NO_ENTRY
    tps_hit: int
    ambiguous: bool     # a single candle touched the stop and a target (or the entry candle touched either): order unknown
    entry_offset_min: int | None = field(default=None, compare=False)   # minutes from the first candle to the entry touch
    stop_offset_min: int | None = field(default=None, compare=False)    # minutes from the first candle to the engine's stop candle
    entry_gap_pct: Decimal | None = field(default=None, compare=False)  # NO_ENTRY only: closest approach of the candle range to the entry, in percent of entry
    stop_gap_pct: Decimal | None = field(default=None, compare=False)   # diagnostic: closest approach to the stop after the entry candle, percent of entry, 2 decimals (0 = touched)
    tp_gap_pct: Decimal | None = field(default=None, compare=False)     # diagnostic: closest approach to the first target not hit, percent of entry, 2 decimals


def load_cards(path: str | Path | None = None, raw_json: str | None = None) -> list[dict]:
    """Cards come from a private source (file path or inline JSON in the environment), never from the repository."""
    raw_json = raw_json if raw_json is not None else os.environ.get("GOLDEN_AUDIT_DATA_JSON")
    if raw_json:
        return json.loads(raw_json)
    path = path or os.environ.get("GOLDEN_AUDIT_DATA_PATH")
    if not path:
        return []
    return json.loads(Path(path).read_text())


def stated_outcome(card: dict) -> Stated | None:
    """What the channel card says happened. Cards without an exit price are manual/last-price closes: not comparable."""
    if card.get("format") != "exit" or not card.get("exit"):
        return None
    final = "STOP" if Decimal(card["exit"]) == Decimal(card["stop"]) else "OTHER"
    return Stated(final=final, tps_hit=sum(1 for f in card.get("tp_hit_flags") or [] if f))


def window(card: dict) -> tuple[datetime, datetime] | None:
    minutes = card.get("duration_min")
    if not minutes:
        return None
    posted = datetime.fromisoformat(card["posted_at"])
    return posted - timedelta(minutes=int(minutes)), posted + MARGIN


def interval_for(start: datetime, end: datetime) -> str:
    return "1m" if (end - start) <= timedelta(minutes=MAX_1M_MINUTES) else "15m"


@dataclass(frozen=True)
class Scan:
    """One pass over the candles: the ordered events plus what the NO_ENTRY finding needs."""
    events: list            # dicts: {"type": ENTRY | AMBIGUOUS | SL | TPn, "candle": candle, "price": Decimal | None}
    entered: bool
    closest: Decimal | None  # closest approach of the candle range to the entry, before the entry touch
    stop_gap: Decimal | None = None   # diagnostic only, never used in a verdict: closest approach to the stop after the entry candle (0 = touched)
    tp_gap: Decimal | None = None     # diagnostic only: closest approach to the first target not hit


def scan_card(card: dict, candles) -> Scan:
    """The single candle scan shared by the audit (engine_outcome) and the MAE/MFE command (card_events), so the
    two can never disagree on the same candles. Entry candle: a touch of the stop or a target there is ambiguous
    (order unknowable). A stop candle that also touches a target not hit earlier is ambiguous; nothing counts after
    the stop. Targets touched in the stop candle are not counted as hit."""
    side, stop, entry = card["side"], Decimal(card["stop"]), Decimal(card["entry"])
    tps = [Decimal(v) for v in card.get("tps") or []]
    events: list = []
    hit: set[int] = set()
    entered = False
    closest: Decimal | None = None
    long = str(side).upper() == "LONG"
    stop_gap: Decimal | None = None
    tp_gaps: dict[int, Decimal] = {}

    def finish() -> Scan:
        unhit = [i for i in range(len(tps)) if i not in hit]
        tp_gap = max(tp_gaps[unhit[0]], Decimal(0)) if unhit and unhit[0] in tp_gaps else None
        return Scan(events, entered, closest, None if stop_gap is None else max(stop_gap, Decimal(0)), tp_gap)

    for candle in sorted(candles, key=lambda c: c.open_time):
        if not entered:
            gap = Decimal(0) if candle.low <= entry <= candle.high else min(abs(candle.low - entry), abs(candle.high - entry))
            closest = gap if closest is None else min(closest, gap)
            if candle.low <= entry <= candle.high:
                entered = True
                events.append({"type": "ENTRY", "candle": candle, "price": entry})
                if _R._candle_stop_hit(side, candle, stop) or any(_R._candle_target_hit(side, candle, v) for v in tps):
                    events.append({"type": "AMBIGUOUS", "candle": candle, "price": None})
            continue
        touched = {i for i, level in enumerate(tps) if _R._candle_target_hit(side, candle, level)}
        stopped = _R._candle_stop_hit(side, candle, stop)
        gap_stop = (candle.low - stop) if long else (stop - candle.high)
        stop_gap = gap_stop if stop_gap is None else min(stop_gap, gap_stop)
        for i, level in enumerate(tps):
            g = (level - candle.high) if long else (candle.low - level)
            tp_gaps[i] = g if i not in tp_gaps else min(tp_gaps[i], g)
        if stopped and touched - hit:
            events.append({"type": "AMBIGUOUS", "candle": candle, "price": None})
        if stopped:
            events.append({"type": "SL", "candle": candle, "price": stop})
            return finish()
        for i in sorted(touched - hit):
            events.append({"type": f"TP{i + 1}", "candle": candle, "price": tps[i]})
        hit |= touched
    return finish()


def engine_outcome(card: dict, candles) -> Engine:
    entry = Decimal(card["entry"])
    ordered = sorted(candles, key=lambda c: c.open_time)
    t0 = ordered[0].open_time if ordered else None

    def minutes(candle) -> int:
        return int((candle.open_time - t0).total_seconds() // 60)

    scan = scan_card(card, ordered)
    if not scan.entered:
        gap_pct = (scan.closest / entry * 100).quantize(Decimal("1")) if scan.closest is not None and entry else None
        return Engine("NO_ENTRY", 0, False, None, None, gap_pct)
    ambiguous = any(e["type"] == "AMBIGUOUS" for e in scan.events)
    entry_offset = minutes(next(e["candle"] for e in scan.events if e["type"] == "ENTRY"))
    tp_hits = sum(1 for e in scan.events if e["type"].startswith("TP"))
    two = Decimal("0.01")
    stop_gap = (scan.stop_gap / entry * 100).quantize(two) if scan.stop_gap is not None and entry else None
    tp_gap = (scan.tp_gap / entry * 100).quantize(two) if scan.tp_gap is not None and entry else None
    stop_ev = next((e for e in scan.events if e["type"] == "SL"), None)
    if stop_ev is not None:
        return Engine("STOP", tp_hits, ambiguous, entry_offset, minutes(stop_ev["candle"]), None, stop_gap, tp_gap)
    return Engine("NONE", tp_hits, ambiguous, entry_offset, None, None, stop_gap, tp_gap)


def compare(stated: Stated, engine: Engine) -> str:
    if engine.final == "NO_ENTRY":
        return "MISMATCH"       # the channel says the trade ran; the candles never reached its entry
    if engine.ambiguous:
        return "AMBIGUOUS"
    if stated.final == engine.final == "STOP" and stated.tps_hit == engine.tps_hit:
        return "MATCH"
    if stated.final == "OTHER" and engine.final == "NONE" and stated.tps_hit == engine.tps_hit:
        return "MATCH"
    if stated.final == "OTHER" and engine.final == "NONE" and engine.tps_hit > stated.tps_hit:
        return "MATCH_ENGINE_ONLY_MORE_TPS"
    return "MISMATCH"


def reason_code(stated: Stated, engine: Engine, verdict: str) -> str | None:
    """Why a card is not a MATCH, in one code. Counts only; no card values."""
    if verdict in ("MATCH", "NOT_COMPARABLE", "NO_DATA", "FETCH_FAILED"):
        return None
    if verdict == "AMBIGUOUS":
        return "AMBIGUOUS_SAME_CANDLE"
    if verdict == "MATCH_ENGINE_ONLY_MORE_TPS":
        return "ENGINE_MORE_TPS"
    if engine.final == "NO_ENTRY":
        return "NO_ENTRY"
    if stated.final == "STOP" and engine.final == "NONE":
        return "STOP_VS_NONE"          # the card says stopped; the candles never touched the stop (close-based stop? moved stop?)
    if stated.final == "OTHER" and engine.final == "STOP":
        return "NONE_VS_STOP"          # the card shows a non-stop exit; the candles wicked the stop first
    if stated.tps_hit != engine.tps_hit:
        return "TP_COUNT"
    return "OTHER"


def run_audit(cards: list[dict], provider, *, market: str = "FUTURES") -> dict:
    rows, counts = [], {}
    for card in cards:
        row = {"post_id": card["post_id"]}
        stated, win = stated_outcome(card), window(card)
        if stated is None or win is None:
            row["verdict"] = "NOT_COMPARABLE"
        else:
            try:
                start, end = win
                candles, _endpoint = provider.fetch(asset=card.get("asset", "BTCUSDT"), market=market,
                                                    interval=interval_for(start, end), start=start, end=end, limit=1500)
                if candles:
                    engine = engine_outcome(card, candles)
                    row["verdict"] = compare(stated, engine)
                    row["reason"] = reason_code(stated, engine, row["verdict"])
                    row["window_min"] = int((end - start).total_seconds() // 60)
                    row["interval"] = interval_for(start, end)
                    row["first_candle_offset_min"] = max(0, int((min(c.open_time for c in candles) - start).total_seconds() // 60))
                    row["stated_tps"], row["engine_tps"] = stated.tps_hit, engine.tps_hit
                    row["entry_offset_min"], row["stop_offset_min"] = engine.entry_offset_min, engine.stop_offset_min
                    row["entry_gap_pct"] = str(engine.entry_gap_pct) if engine.entry_gap_pct is not None else None
                    row["stop_gap_pct"] = str(engine.stop_gap_pct) if engine.stop_gap_pct is not None else None
                    row["tp_gap_pct"] = str(engine.tp_gap_pct) if engine.tp_gap_pct is not None else None
                else:
                    row["verdict"] = "NO_DATA"
            except Exception as exc:  # noqa: BLE001 - one bad card must not stop the audit; the reason class is kept
                logger.warning("golden audit fetch failed: post_id=%s error_type=%s", card["post_id"], type(exc).__name__)
                row["verdict"] = "FETCH_FAILED"
        counts[row["verdict"]] = counts.get(row["verdict"], 0) + 1
        rows.append(row)
    return {"total": len(cards), "counts": counts, "rows": rows}


def format_summary(result: dict) -> str:
    lines = [f"Golden replay audit (read-only): {result['total']} cards",
             "A MISMATCH is a finding to look at on the card, not proof: the start time is estimated from the card duration."]
    lines += [f"{k}: {v}" for k, v in sorted(result["counts"].items())]
    reasons: dict[str, int] = {}
    for r in result["rows"]:
        if r.get("reason"):
            reasons[r["reason"]] = reasons.get(r["reason"], 0) + 1
    if reasons:
        lines.append("Reasons: " + ", ".join(f"{k}={v}" for k, v in sorted(reasons.items())))
    by_verdict: dict[str, list] = {}
    for r in result["rows"]:
        by_verdict.setdefault(r["verdict"], []).append(r["post_id"])
    for verdict in sorted(by_verdict):   # every card's verdict, ids only, so two runs can be compared card by card
        lines.append(f"Per card {verdict}: " + " ".join(str(i) for i in sorted(by_verdict[verdict])))
    bad = [r for r in result["rows"] if r["verdict"] in {"MISMATCH", "NO_DATA", "FETCH_FAILED"}]
    for r in bad[:30]:
        parts = [str(r["post_id"]), r["verdict"]]
        if r.get("reason"):
            parts.append(r["reason"])
        if r.get("window_min") is not None:
            parts.append(f"win={r['window_min']}m iv={r['interval']} t0+{r['first_candle_offset_min']}m tp={r['stated_tps']}/{r['engine_tps']}")
        if r.get("entry_gap_pct") is not None:
            parts.append(f"gap={r['entry_gap_pct']}%")
        if r.get("stop_gap_pct") is not None:
            parts.append(f"sgap={r['stop_gap_pct']}%")
        if r.get("tp_gap_pct") is not None:
            parts.append(f"tgap={r['tp_gap_pct']}%")
        if r.get("stop_offset_min") is not None:
            parts.append(f"stop@+{r['stop_offset_min']}m")
        lines.append(" ".join(parts))
    return "\n".join(lines)


# ── Window-shift probe (read-only diagnostic) ─────────────────────────────────
# Tests hypothesis H1 (the window start is estimated from the card duration): shift the window START by
# +/-1..3 candles of the card's own audit interval (the end is unchanged) and count verdict flips, plus
# a wider negative sweep (-6/-12/-24/-48) for stops touched minutes before the estimated window start.
# A MISMATCH->MATCH flip under a small shift supports H1 for that card; MATCH control cards flipping
# away under the same shifts measure window sensitivity instead. Never used in any verdict.

SHIFT_PROBE_SHIFTS = (-48, -24, -12, -6, -3, -2, -1, 1, 2, 3)
MATCH_FAMILY = {"MATCH", "MATCH_ENGINE_ONLY_MORE_TPS"}


def shifted_verdict(card: dict, provider, shift: int, *, market: str = "FUTURES") -> str | None:
    """The verdict with the window start moved by `shift` candles of the audit interval; None when the
    card is not comparable (no exit or no duration). Reuses the shared scan/compare path unchanged."""
    stated, win = stated_outcome(card), window(card)
    if stated is None or win is None:
        return None
    start, end = win
    iv = interval_for(start, end)
    step = timedelta(minutes=1 if iv == "1m" else 15)
    try:
        candles, _endpoint = provider.fetch(asset=card.get("asset", "BTCUSDT"), market=market, interval=iv,
                                            start=start + shift * step, end=end, limit=1500)
        if not candles:
            return "NO_DATA"
        return compare(stated, engine_outcome(card, candles))
    except Exception as exc:  # noqa: BLE001 - one failed fetch records FETCH_FAILED for the card; the probe continues
        logger.warning("golden shift probe fetch failed: post_id=%s shift=%s error_type=%s",
                       card.get("post_id"), shift, type(exc).__name__)
        return "FETCH_FAILED"


def run_shift_probe(cards: list[dict], provider, *, shifts=SHIFT_PROBE_SHIFTS, market: str = "FUTURES") -> dict:
    rows = []
    for card in cards:
        base = shifted_verdict(card, provider, 0, market=market)
        if base is None:
            continue                      # NOT_COMPARABLE cards carry no verdict to flip
        rows.append({"post_id": card["post_id"], "base": base,
                     "shifts": {s: shifted_verdict(card, provider, s, market=market) for s in shifts}})
    return {"total": len(rows), "shifts": list(shifts), "rows": rows}


def format_shift_summary(result: dict) -> str:
    lines = [f"Golden window-shift probe (read-only): {result['total']} comparable cards",
             "The shift moves the window start by N candles of the card's audit interval (end unchanged); negative = earlier.",
             "A MISMATCH->MATCH flip under a small shift supports the window-timing hypothesis for that card;",
             "control flips (MATCH->away) measure window sensitivity. Not a verdict change."]
    bases: dict[str, int] = {}
    for r in result["rows"]:
        bases[r["base"]] = bases.get(r["base"], 0) + 1
    lines.append("Baseline: " + ", ".join(f"{k}={v}" for k, v in sorted(bases.items())))
    by_base: dict[str, list] = {}
    for r in result["rows"]:
        by_base.setdefault(r["base"], []).append(r["post_id"])
    for verdict in sorted(by_base):   # every comparable card's shift-0 verdict, ids only, like the audit
        lines.append(f"Baseline {verdict}: " + " ".join(str(i) for i in sorted(by_base[verdict])))
    for s in result["shifts"]:
        into = sorted(r["post_id"] for r in result["rows"]
                      if r["base"] == "MISMATCH" and r["shifts"][s] in MATCH_FAMILY)
        away = sorted(r["post_id"] for r in result["rows"]
                      if r["base"] == "MATCH" and r["shifts"][s] not in MATCH_FAMILY)
        other = sum(1 for r in result["rows"]
                    if r["base"] not in ("MISMATCH", "MATCH") and r["shifts"][s] != r["base"])
        lines.append(f"shift {s:+d}: MISMATCH->MATCH {len(into)} [{' '.join(str(i) for i in into) or '-'}] "
                     f"| MATCH->away {len(away)} [{' '.join(str(i) for i in away) or '-'}] | other flips {other}")
    return "\n".join(lines)
