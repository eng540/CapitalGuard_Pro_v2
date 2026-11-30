"""Read-only comparison of stored real trade cards with the candle hit logic. No database, no sends."""
from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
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


def engine_outcome(card: dict, candles) -> Engine:
    side, stop, entry = card["side"], Decimal(card["stop"]), Decimal(card["entry"])
    tps = [Decimal(v) for v in card.get("tps") or []]
    hit: set[int] = set()
    ambiguous = False
    entered = False
    for candle in sorted(candles, key=lambda c: c.open_time):
        if not entered:
            if candle.low <= entry <= candle.high:
                entered = True
                # Order inside the entry candle is unknowable: a touch of the stop or a target there is ambiguous.
                if _R._candle_stop_hit(side, candle, stop) or any(_R._candle_target_hit(side, candle, v) for v in tps):
                    ambiguous = True
            continue
        touched = {i for i, level in enumerate(tps) if _R._candle_target_hit(side, candle, level)}
        stopped = _R._candle_stop_hit(side, candle, stop)
        if stopped and touched - hit:
            ambiguous = True
        if stopped:
            return Engine("STOP", len(hit), ambiguous)
        hit |= touched
    if not entered:
        return Engine("NO_ENTRY", 0, False)
    return Engine("NONE", len(hit), ambiguous)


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
                row["verdict"] = compare(stated, engine_outcome(card, candles)) if candles else "NO_DATA"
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
    bad = [str(r["post_id"]) for r in result["rows"] if r["verdict"] in {"MISMATCH", "NO_DATA", "FETCH_FAILED"}]
    if bad:
        lines.append("Check: " + ", ".join(bad[:30]))
    return "\n".join(lines)
