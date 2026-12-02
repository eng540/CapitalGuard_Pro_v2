"""Compare /charteval results against truth JSON. Counts-only accuracy report.

Usage: python3 compare.py RESULTS_DIR
RESULTS_DIR holds one charteval_result JSON per image, named <truth-name>.json
(the charteval_result.json content, renamed to the chart's truth name).

Metrics:
- wrong_price: extracted price not in truth levels (zero-wrong gate, LABELED and PRICE_TAGGED separately)
- missed: truth level not extracted
- role_correct: role matches truth role (LABELED levels only)
- distractor_hit: extracted price equals a known distractor (axis label / last price)
- no_levels_correct: expect=no_levels image produced no levels
"""
from __future__ import annotations

import json
import sys
from decimal import Decimal
from pathlib import Path

TRUTH = Path(__file__).parent / "truth"


def norm(value) -> str | None:
    try:
        return format(Decimal(str(value).replace(",", "").strip()).normalize(), "f")
    except Exception:
        return None


def main(results_dir: str) -> int:
    rows = []
    totals = {"images": 0, "levels_truth": 0, "extracted": 0, "correct": 0,
              "wrong_labeled": 0, "wrong_tagged": 0, "missed": 0,
              "role_total": 0, "role_correct": 0, "distractor_hits": 0,
              "no_levels_images": 0, "no_levels_correct": 0}
    for truth_path in sorted(TRUTH.glob("*.json")):
        truth = json.loads(truth_path.read_text())
        result_path = Path(results_dir) / truth_path.name
        if not result_path.exists():
            continue
        result = json.loads(result_path.read_text())
        totals["images"] += 1
        got = ((result.get("chart_levels") or {}).get("levels")) or []
        got_prices = {norm(l.get("price")): l for l in got if norm(l.get("price"))}
        truth_levels = truth.get("levels") or []
        truth_prices = {norm(l["price"]): l for l in truth_levels}
        distractors = {norm(d) for d in truth.get("distractors") or []}

        if truth.get("expect") == "no_levels":
            totals["no_levels_images"] += 1
            if not got:
                totals["no_levels_correct"] += 1
            else:
                rows.append(f"FALSE-LEVELS {truth['name']}: extracted {sorted(got_prices)} on a no-levels image")
            # any extraction on a no-levels image also counts as wrong
            for p, l in got_prices.items():
                totals["extracted"] += 1
                key = "wrong_labeled" if l.get("level_class") == "LABELED" else "wrong_tagged"
                totals[key] += 1
            continue

        totals["levels_truth"] += len(truth_prices)
        for p, l in got_prices.items():
            if p in distractors:
                totals["distractor_hits"] += 1
                rows.append(f"DISTRACTOR {truth['name']}: {p} is an axis/last-price value")
            if p in truth_prices:
                t = truth_prices[p]
                # The gate counts wrong ROLES as wrong reads (reviewer): a LABELED read with the wrong role,
                # and a LABELED read on a level whose truth has no printed role, are both wrong_labeled.
                if l.get("level_class") == "LABELED" and (t["class"] != "LABELED" or l.get("role") != t["role"]):
                    totals["extracted"] += 1
                    totals["wrong_labeled"] += 1
                    rows.append(f"WRONG-ROLE {truth['name']}: {p} read {l.get('role')}/LABELED, truth {t['role']}/{t['class']}")
                    continue
                totals["correct"] += 1
                totals["extracted"] += 1
                if t["class"] == "LABELED" and l.get("level_class") == "LABELED":
                    totals["role_total"] += 1
                    totals["role_correct"] += 1
            else:
                totals["extracted"] += 1
                key = "wrong_labeled" if l.get("level_class") == "LABELED" else "wrong_tagged"
                totals[key] += 1
                rows.append(f"WRONG {truth['name']}: {p} ({l.get('level_class')}) not in truth")
        for p in truth_prices:
            if p not in got_prices:
                totals["missed"] += 1
                rows.append(f"MISSED {truth['name']}: {p}")

    for row in rows:
        print(row)
    print(json.dumps(totals, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "results"))
