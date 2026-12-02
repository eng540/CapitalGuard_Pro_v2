"""Per-field accuracy of extraction readings against a hand-checked reference set. Pure python, no network.

reference.jsonl, one object per line (hand checked by the owner):
  {"id": "...", "kind": "new_signal|update|cancel|confirm|non_signal",
   "expected": {"asset": "BTCUSDT", "side": "LONG", "entry": "64200", "stop_loss": "63100",
                "targets": ["65500", "67000"], "close_percents": [50, 50], "leverage": "20x"},
   "links_to": "<reference id of the original signal>" }        (update/cancel/confirm only)
readings.jsonl, one object per line (a reading of the same id by one method):
  {"id": "...", "method": "ai|local_parser", "kind": "...", "final": {same shape as expected, or null},
   "contract": {extraction contract v1, optional}, "links_to": "..."}

Usage: python scripts/ai_eval/evaluate.py reference.jsonl readings.jsonl [--method ai]
Output: JSON with per-field accuracy, invention rate (value present but not in the source), kind accuracy, link
accuracy, and the thresholds the owner must approve (printed as PROPOSED, never enforced here).
"""
from __future__ import annotations

import json
import sys
from decimal import Decimal, InvalidOperation

FIELDS = ("asset", "side", "entry", "stop_loss", "targets", "close_percents", "leverage")
# PROPOSED for owner approval. Money fields must be near-perfect; anything below goes to review, not to staging.
PROPOSED_THRESHOLDS = {
    "asset": 0.99, "side": 0.99, "entry": 0.98, "stop_loss": 0.98, "targets": 0.97, "close_percents": 0.95,
    "leverage": 0.95, "kind": 0.95, "link": 0.95, "invention_rate_max": 0.005, "min_reference_size": 100,
}


def _num(v):
    try:
        return Decimal(str(v).replace(",", "").lower().rstrip("x").strip())
    except (InvalidOperation, ValueError):
        return None


def _same(field, a, b) -> bool:
    if a is None or b is None:
        return a is None and b is None
    if field in ("entry", "stop_loss"):
        return _num(a) is not None and _num(a) == _num(b)
    if field in ("targets", "close_percents"):
        la, lb = list(a), list(b)
        return len(la) == len(lb) and all(_num(x) is not None and _num(x) == _num(y) for x, y in zip(la, lb))
    if field == "leverage":
        return _num(a) is not None and _num(a) == _num(b)
    return str(a).upper() == str(b).upper()


def _read(path):
    with open(path, encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def evaluate(reference: list, readings: list, method: str | None = None) -> dict:
    ref = {r["id"]: r for r in reference}
    got = {}
    for r in readings:
        if method and r.get("method") != method:
            continue
        got[r["id"]] = r
    per = {f: {"right": 0, "wrong": 0, "missed": 0, "extra": 0} for f in FIELDS}
    kinds = {"right": 0, "total": 0}
    links = {"right": 0, "total": 0}
    invented = checked = 0
    unread = 0
    for rid, r in ref.items():
        g = got.get(rid)
        if g is None:
            unread += 1
            continue
        kinds["total"] += 1
        kinds["right"] += int(g.get("kind") == r.get("kind"))
        if r.get("kind") in ("update", "cancel", "confirm"):
            links["total"] += 1
            links["right"] += int(g.get("links_to") == r.get("links_to"))
        exp, fin = r.get("expected") or {}, g.get("final") or {}
        for f in FIELDS:
            e, a = exp.get(f), fin.get(f)
            if e is None and a is None:
                continue
            if e is None:
                per[f]["extra"] += 1
            elif a is None:
                per[f]["missed"] += 1
            elif _same(f, a, e):
                per[f]["right"] += 1
            else:
                per[f]["wrong"] += 1
        for name, fld in ((g.get("contract") or {}).get("fields") or {}).items():
            items = [fld] if isinstance(fld, dict) else [x for t in fld for x in t.values()]
            for it in items:
                if it.get("value") is not None:
                    checked += 1
                    invented += int(it.get("status") == "INFERRED" and name in ("asset", "side", "entry", "stop_loss", "targets"))
    out = {"reference_size": len(ref), "unread": unread, "fields": {}}
    for f, c in per.items():
        n = sum(c.values())
        out["fields"][f] = dict(c, n=n, accuracy=(round(c["right"] / n, 4) if n else None))
    out["kind_accuracy"] = round(kinds["right"] / kinds["total"], 4) if kinds["total"] else None
    out["link_accuracy"] = round(links["right"] / links["total"], 4) if links["total"] else None
    out["invention_rate"] = round(invented / checked, 4) if checked else None
    out["PROPOSED_thresholds_for_owner_approval"] = PROPOSED_THRESHOLDS
    return out


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    m = sys.argv[sys.argv.index("--method") + 1] if "--method" in sys.argv else None
    if m in args:
        args.remove(m)
    print(json.dumps(evaluate(_read(args[0]), _read(args[1]), m), ensure_ascii=False, indent=2))
