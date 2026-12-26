"""Admin-only, read-only evaluation of the single-truth reader. Not wired into any live path.
Text in -> structured reading out. Calls the ai-service /ai/read_signal (off unless SINGLE_TRUTH_READER_ENABLED=1 there)."""
from __future__ import annotations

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
        from capitalguard.application.services.ai_service_auth import ai_service_headers
        resp = await client.post(url, json={"text": text, "feedback": feedback}, headers=ai_service_headers())
    except Exception as exc:
        raise S.AiProviderError(type(exc).__name__)
    finally:
        if own:
            await client.aclose()
    if resp.status_code == 404:
        raise ReaderDisabled()
    if resp.status_code != 200:
        # 429 is not retried here: the caller owns the shared quota pause
        # and needs the provider hint, not three blind attempts.
        error = S.AiProviderError(str(resp.status_code), transient=resp.status_code >= 500)
        try:
            error.provider_usage = json.loads(resp.headers.get("x-provider-usage") or "")
            if not isinstance(error.provider_usage, dict):
                error.provider_usage = None
        except Exception:
            error.provider_usage = None
        if resp.status_code == 429:
            try:
                error.retry_after_seconds = max(0.0, float(resp.headers.get("retry-after") or 45.0))
            except (TypeError, ValueError):
                error.retry_after_seconds = 45.0
        raise error
    try:
        body = resp.json()
    except ValueError:
        raise S.AiProviderError("bad_json")
    if body.get("status") == "ok" and isinstance(body.get("reply"), dict):
        reply = dict(body["reply"])
        if body.get("route"):
            reply["_reader_route"] = str(body["route"])[:120]  # active reader route, no secrets
        if isinstance(body.get("provider_usage"), dict):
            reply["_provider_usage"] = body["provider_usage"]
        return reply
    if body.get("status") == "malformed":
        out = {"message_kind": "?"}          # becomes a SCHEMA failure and a re-ask
        if isinstance(body.get("provider_usage"), dict):
            out["_provider_usage"] = body["provider_usage"]
        return out
    error = S.AiProviderError(str(body.get("status")))
    if isinstance(body.get("provider_usage"), dict):
        error.provider_usage = body["provider_usage"]
    raise error


def _plain(reading: Optional[S.Reading]) -> Optional[dict]:
    if reading is None:
        return None
    lv = lambda rows: [{k: (str(v) if v is not None else None) for k, v in r.items() if k != "evidence"} for r in rows]
    return {"kind": reading.kind, "asset": reading.asset, "side": reading.side, "side_source": reading.side_source,
            "entry_kind": reading.entry_kind, "entries": lv(reading.entries), "stop_loss": str(reading.stop_loss) if reading.stop_loss else None,
            "targets": lv(reading.targets), "market": reading.market, "leverage": reading.leverage}


async def evaluate(items: list, ai_call=call_reader, max_reasks: int = 2, **reader_kw) -> dict:
    """items: [{"id": str, "text": str}]. Sequential (free-tier friendly). Returns {"results": [...], "summary": {...}}."""
    results = []
    accepted = items[:MAX_ITEMS]
    omitted = len(items) - len(accepted)
    for it in accepted:
        text = str(it.get("text") or "")[:MAX_CHARS]
        if len(text) < 5:
            results.append({"id": str(it.get("id")), "status": "SKIPPED_EMPTY", "attempts": 0, "failures": [], "reading": None})
            continue
        out = await S.read_single_truth(text, ai_call, max_reasks=max_reasks, **reader_kw)
        results.append({"id": str(it.get("id")), "status": out.status, "attempts": out.attempts,
                        "failures": [{"code": f.code, "field": f.field} for f in out.failures], "reading": _plain(out.reading),
                        "error": out.error})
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
    return {"results": results, "summary": summary}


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
