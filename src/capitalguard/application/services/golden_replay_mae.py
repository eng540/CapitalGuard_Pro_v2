"""Read-only per-card MAE/MFE for the golden cards. Reuses the audit's card loading, window and candle
path, and replay_measurement.measure for the numbers. No database, no sends, nothing is written."""
from __future__ import annotations

import logging
from decimal import Decimal

from capitalguard.application.services import golden_replay_audit as audit
from capitalguard.application.services.replay_measurement import Levels, measure

logger = logging.getLogger(__name__)


def card_events(card: dict, candles) -> list[dict]:
    """Engine events (ENTRY / TPn / SL / AMBIGUOUS) from the audit's own shared scan (golden_replay_audit.scan_card),
    so a measurement always agrees with the audit's verdict on the same candles."""
    return [{"type": e["type"], "timestamp": e["candle"].open_time, "price": e["price"]}
            for e in audit.scan_card(card, candles).events]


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
