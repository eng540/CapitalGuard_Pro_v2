"""Run the local parser over the practice messages and score it with evaluate.py. Usage: PYTHONPATH=src:. python scripts/ai_eval/practice/run_local.py"""
import json, sys
from capitalguard.application.services.historical_parser_service import HistoricalParserService
from capitalguard.application.services.parsing_service import ParsingService
from capitalguard.infrastructure.db.repository import ParsingRepository
from scripts.ai_eval.evaluate import evaluate
from scripts.ai_eval.practice.messages import SET

P = HistoricalParserService(ParsingService(ParsingRepository))
ref, rd, rows = [], [], []
for mid, text, exp in SET:
    ref.append({"id": mid, "kind": "new_signal" if exp else "non_signal", "expected": exp or {}})
    r = P.parse(text)
    d = r.data if r.parse_status == "PARSED" else None
    final = None
    if d:
        final = {"asset": d.get("asset"), "side": d.get("side"), "entry": str(d.get("entry")) if d.get("entry") is not None else None,
                 "stop_loss": str(d.get("stop_loss")) if d.get("stop_loss") is not None else None,
                 "targets": [str(t.get("price")) for t in d.get("targets") or []], "close_percents": None, "leverage": str(d["leverage"]) if d.get("leverage") else None}
    rd.append({"id": mid, "method": "local_parser", "kind": "new_signal" if d else "non_signal", "final": final})
    rows.append((mid, r.parse_status, final))
print(json.dumps(evaluate(ref, rd, "local_parser"), indent=1, default=str)[:3500])
for row in rows:
    print(row[0], row[1], (row[2] or {}).get("asset"), (row[2] or {}).get("entry"), (row[2] or {}).get("stop_loss"), (row[2] or {}).get("targets"))
