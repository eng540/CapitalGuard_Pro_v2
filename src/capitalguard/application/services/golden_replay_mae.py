"""Read-only per-card MAE/MFE for the golden cards. Reuses the audit's card loading, window and candle
path, and replay_measurement.measure for the numbers. No database, no sends, nothing is written."""
from __future__ import annotations

import logging
from decimal import Decimal

from capitalguard.application.services import golden_replay_audit as audit
from capitalguard.application.services.historical_market_replay_service import HistoricalMarketReplayService as _R
from capitalguard.application.services.replay_measurement import Levels, measure

logger = logging.getLogger(__name__)


def card_events(card: dict, candles) -> list[dict]:
    """Engine events (ENTRY / TPn / SL / AMBIGUOUS) synthesized from the same candle scan and the same touch
    logic the audit uses, so a measurement always agrees with the audit's verdict on the same inputs."""
    side, stop, entry = card["side"], Decimal(card["stop"]), Decimal(card["entry"])
    tps = [Decimal(v) for v in card.get("tps") or []]
    events: list[dict] = []
    hit: set[int] = set()
    entered = False
    for candle in sorted(candles, key=lambda c: c.open_time):
        if not entered:
            if candle.low <= entry <= candle.high:
                entered = True
                events.append({"type": "ENTRY", "timestamp": candle.open_time, "price": entry})
                # Order inside the entry candle is unknowable: a touch of the stop or a target there is ambiguous.
                if _R._candle_stop_hit(side, candle, stop) or any(_R._candle_target_hit(side, candle, v) for v in tps):
                    events.append({"type": "AMBIGUOUS", "timestamp": candle.open_time, "price": None})
            continue
        touched = {i for i, level in enumerate(tps) if _R._candle_target_hit(side, candle, level)}
        stopped = _R._candle_stop_hit(side, candle, stop)
        if stopped and touched - hit:
            events.append({"type": "AMBIGUOUS", "timestamp": candle.open_time, "price": None})
        if stopped:
            events.append({"type": "SL", "timestamp": candle.open_time, "price": stop})
            return events          # nothing after the stop counts, same as the audit
        for i in sorted(touched - hit):
            events.append({"type": f"TP{i + 1}", "timestamp": candle.open_time, "price": tps[i]})
        hit |= touched
    return events


def run_mae(cards: list[dict], provider, *, market: str = "FUTURES") -> dict:
    rows, counts = [], {}
    for card in cards:
        row = {"post_id": card["post_id"], "status": None, "mfe_pct": None, "mae_pct": None,
               "entry_offset_min": None, "stop_offset_min": None, "ambiguous": False}
        win = audit.window(card)
        if win is None:
            row["status"] = "NOT_COMPARABLE"
        else:
            try:
                start, end = win
                candles, _endpoint = provider.fetch(asset=card.get("asset", "BTCUSDT"), market=market,
                                                    interval=audit.interval_for(start, end), start=start, end=end, limit=1500)
                if not candles:
                    row["status"] = "NO_DATA"
                else:
                    events = card_events(card, candles)
                    levels = Levels(card["side"], Decimal(card["entry"]), Decimal(card["stop"]),
                                    tuple(Decimal(v) for v in card.get("tps") or []))
                    m = measure(levels, events, candles, window_start=start)
                    row["ambiguous"] = bool(m.get("ambiguous"))
                    row["entry_offset_min"] = m.get("time_to_entry_min")
                    row["mfe_pct"], row["mae_pct"] = m.get("mfe_pct"), m.get("mae_pct")
                    sl = next((e for e in m.get("timeline") or [] if e["event"] == "SL"), None)
                    if m.get("status") == "NOT_ENTERED":
                        row["status"] = "NO_ENTRY"
                    else:
                        row["status"] = "OK"
                        if sl is not None:
                            row["stop_offset_min"] = (m.get("time_to_entry_min") or 0) + (sl.get("minutes_from_entry") or 0)
            except Exception as exc:  # noqa: BLE001 - one bad card must not stop the run; the reason class is kept
                logger.warning("golden mae fetch failed: post_id=%s error_type=%s", card["post_id"], type(exc).__name__)
                row["status"] = "FETCH_FAILED"
        counts[row["status"]] = counts.get(row["status"], 0) + 1
        rows.append(row)
    return {"total": len(cards), "counts": counts, "rows": rows}


def format_mae_summary(result: dict) -> str:
    lines = [f"Golden replay MAE/MFE (read-only): {result['total']} cards",
             "MAE/MFE are measured from the candles between entry and close; the start time is estimated from the card duration."]
    lines += [f"{k}: {v}" for k, v in sorted(result["counts"].items())]
    ambiguous = [str(r["post_id"]) for r in result["rows"] if r["ambiguous"]]
    lines.append("AMBIGUOUS ids: " + (", ".join(ambiguous) if ambiguous else "none"))
    for r in result["rows"]:
        if r["status"] != "OK":
            lines.append(f"{r['post_id']} {r['status']}")
            continue
        parts = [str(r["post_id"]), f"mfe={r['mfe_pct']}%", f"mae={r['mae_pct']}%",
                 f"entry@+{r['entry_offset_min']}m"]
        if r["stop_offset_min"] is not None:
            parts.append(f"stop@+{r['stop_offset_min']}m")
        parts.append(f"amb={1 if r['ambiguous'] else 0}")
        lines.append(" ".join(parts))
    return "\n".join(lines)
