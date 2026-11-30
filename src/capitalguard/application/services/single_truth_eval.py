"""Admin-only, read-only evaluation of the single-truth reader. Not wired into any live path.
Text in -> structured reading out. Calls the ai-service /ai/read_signal (off unless SINGLE_TRUTH_READER_ENABLED=1 there)."""
from __future__ import annotations

import asyncio
import json
import logging
import os
from collections import Counter
from typing import Any, Optional

import httpx

from capitalguard.application.services import single_truth_extraction as S

log = logging.getLogger(__name__)
MAX_ITEMS = 120
MAX_CHARS = 6000


class ReaderDisabled(Exception):
    pass


def _url() -> Optional[str]:
    base = os.getenv("AI_SERVICE_URL")
    return (base.rsplit("/", 1)[0] + "/read_signal") if base else None


async def call_reader(text: str, feedback: Optional[str], client: Optional[httpx.AsyncClient] = None) -> dict:
    url = _url()
    if not url:
        raise S.AiProviderError("no url", transient=False)
    own = client is None
    client = client or httpx.AsyncClient(timeout=45.0)
    try:
        resp = await client.post(url, json={"text": text, "feedback": feedback})
    except Exception as exc:
        raise S.AiProviderError(type(exc).__name__)
    finally:
        if own:
            await client.aclose()
    if resp.status_code == 404:
        raise ReaderDisabled()
    if resp.status_code != 200:
        ra = None
        try:
            ra = min(120.0, float(resp.headers.get("retry-after"))) if resp.headers.get("retry-after") else None
        except (TypeError, ValueError):
            ra = None
        raise S.AiProviderError(str(resp.status_code), transient=resp.status_code == 429 or resp.status_code >= 500, retry_after=ra)
    try:
        body = resp.json()
    except ValueError:
        raise S.AiProviderError("bad_json")
    if body.get("status") == "ok" and isinstance(body.get("reply"), dict):
        return body["reply"]
    if body.get("status") == "malformed":
        return {"message_kind": "?"}          # becomes a SCHEMA failure and a re-ask
    raise S.AiProviderError(str(body.get("status")))


def _plain(reading: Optional[S.Reading]) -> Optional[dict]:
    if reading is None:
        return None
    lv = lambda rows: [{k: (str(v) if v is not None else None) for k, v in r.items() if k != "evidence"} for r in rows]
    return {"kind": reading.kind, "asset": reading.asset, "side": reading.side, "side_source": reading.side_source,
            "entry_kind": reading.entry_kind, "entries": lv(reading.entries), "stop_loss": str(reading.stop_loss) if reading.stop_loss else None,
            "targets": lv(reading.targets), "market": reading.market, "leverage": reading.leverage}


ITEM_TIMEOUT = 330.0      # hard per-item bound: a stuck item becomes PENDING("item_timeout") and the run continues
ITEM_DEADLINE = 240.0     # the reader's own deadline per item; long enough to wait out a provider cooldown
PROVIDER_RETRIES = 4
PROVIDER_BACKOFF = (2.0, 5.0, 10.0, 20.0)


def summarize(results: list, omitted: int = 0, aborted: Optional[str] = None, not_evaluated: int = 0) -> dict:
    st = Counter(r["status"] for r in results)
    kinds = Counter((r["reading"] or {}).get("kind") for r in results if r["reading"])
    codes = Counter(f["code"] for r in results for f in r["failures"])
    summary = {"total": len(results), "status": dict(st), "kinds": dict(kinds), "failure_codes": dict(codes),
               "reasked": sum(1 for r in results if r["attempts"] > 1), "first_try_read": sum(1 for r in results if r["status"] == S.READ and r["attempts"] == 1)}
    pending_errors = Counter(r["error"] for r in results if r["status"] == S.PENDING and r["error"])
    if pending_errors:
        summary["pending_errors"] = dict(pending_errors)
    if omitted > 0:
        summary["omitted_over_cap"] = omitted
    if aborted:
        summary["aborted"] = aborted
        summary["not_evaluated"] = not_evaluated
    return summary


async def evaluate(items: list, ai_call=call_reader, max_reasks: int = 2, sink: Optional[list] = None,
                   item_timeout: float = ITEM_TIMEOUT, **reader_kw) -> dict:
    """items: [{"id": str, "text": str}]. Sequential (free-tier friendly), paced by the shared provider gate.
    Every finished item is appended to `sink` as it completes, so an overall abort keeps the partial results.
    A failed, timed-out or rate-limited read is PENDING, never READ, and never dropped."""
    results = sink if sink is not None else []
    accepted = items[:MAX_ITEMS]
    omitted = len(items) - len(accepted)
    reader_kw.setdefault("deadline", ITEM_DEADLINE)
    reader_kw.setdefault("provider_retries", PROVIDER_RETRIES)
    reader_kw.setdefault("provider_backoff", PROVIDER_BACKOFF)
    reader_kw.setdefault("gate", S.GATE)
    for it in accepted:
        text = str(it.get("text") or "")[:MAX_CHARS]
        if len(text) < 5:
            results.append({"id": str(it.get("id")), "status": "SKIPPED_EMPTY", "attempts": 0, "failures": [], "reading": None})
            continue
        try:
            out = await asyncio.wait_for(S.read_single_truth(text, ai_call, max_reasks=max_reasks, **reader_kw), timeout=item_timeout)
        except (asyncio.TimeoutError, TimeoutError):
            log.warning("extract eval item %s timed out after %.0fs", it.get("id"), item_timeout)
            out = S.Outcome(S.PENDING, None, [], 0, error="item_timeout")
        results.append({"id": str(it.get("id")), "status": out.status, "attempts": out.attempts,
                        "failures": [{"code": f.code, "field": f.field} for f in out.failures], "reading": _plain(out.reading),
                        "error": out.error})
    return {"results": results, "summary": summarize(results, omitted)}


def result_line(r: dict) -> str:
    """One compact JSON object per evaluated item: copyable as plain text when the JSON document cannot be downloaded."""
    reading = r.get("reading") or {}
    slim = {"id": r.get("id"), "status": r.get("status"), "kind": reading.get("kind"),
            "asset": reading.get("asset"), "side": reading.get("side"), "entry_kind": reading.get("entry_kind"),
            "entries": reading.get("entries"), "sl": reading.get("stop_loss"),
            "targets": reading.get("targets"), "market": reading.get("market"), "lev": reading.get("leverage"),
            "fails": [f["code"] for f in r.get("failures", [])], "error": r.get("error")}
    return json.dumps({k: v for k, v in slim.items() if v not in (None, [], {})}, ensure_ascii=False, separators=(",", ":"))


def format_result_chunks(results: list, limit: int = 3900) -> list:
    """The per-item lines packed into messages under the Telegram text limit."""
    chunks, current = [], ""
    for r in results:
        line = result_line(r)
        if current and len(current) + len(line) + 1 > limit:
            chunks.append(current)
            current = ""
        current = line if not current else current + "\n" + line
    if current:
        chunks.append(current)
    return chunks


def format_summary(summary: dict) -> str:
    note = ""
    if summary.get("omitted_over_cap"):
        note = f" (NOTE: {summary['omitted_over_cap']} items over the {MAX_ITEMS} cap were NOT evaluated; split the cohort and rerun)"
    return "extracteval: " + json.dumps(summary, ensure_ascii=False, sort_keys=True) + note
