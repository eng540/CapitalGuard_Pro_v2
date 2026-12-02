import asyncio
from types import SimpleNamespace
import pytest
from capitalguard.application.services import historical_ai_routing as r

TEXT = "BTCUSDT LONG\nEntry: 100\nSL: 90\nTP1 110 50%\nTP2 120 50%"
AI = {"status": "success", "data": {"asset": "BTCUSDT", "side": "LONG", "entry": 100, "stop_loss": 90,
      "targets": [{"price": 110, "close_percent": 50}, {"price": 120, "close_percent": 50}]}}


def local(data=None, status="PARSED"):
    return SimpleNamespace(data=data or {}, parse_status=status, parser_path="regex")


def run(loc, reply, text=TEXT):
    async def call(_):
        if isinstance(reply, Exception):
            raise reply
        return reply
    return asyncio.run(r.route_text_ai_first(loc, text, call))


def test_conflict_does_not_flag(monkeypatch):
    monkeypatch.delenv("HISTORICAL_LOCAL_AUTHORITY", raising=False)
    loc = local({"asset": "BTCUSDT", "side": "SHORT", "entry": 99, "stop_loss": 95, "targets": [{"price": 80, "close_percent": 100, "pct_observed": True}]})
    d = run(loc, AI)
    assert d.outcome == r.AI_PARSED and not d.conflicts and d.failure_class is None
    assert d.data["side"] == "LONG" and d.data["entry"] == 100


def test_ai_failure_has_no_local_values(monkeypatch):
    monkeypatch.delenv("HISTORICAL_LOCAL_AUTHORITY", raising=False)
    loc = local({"asset": "BTCUSDT", "side": "LONG", "entry": 100, "stop_loss": 90, "targets": [{"price": 110, "close_percent": 100}]})
    d = run(loc, r.AiProviderError("transport"))
    assert d.outcome == r.PROVIDER_FAILURE and d.data == {} and not d.stage


def test_closed_post_keys_carried(monkeypatch):
    monkeypatch.delenv("HISTORICAL_LOCAL_AUTHORITY", raising=False)
    d = run(local({"exit_price": 105.0, "reported_pnl_pct": 5.0}, "PARTIAL"), AI)
    assert d.data["exit_price"] == 105.0 and d.data["reported_pnl_pct"] == 5.0


def test_stated_split_marked(monkeypatch):
    monkeypatch.delenv("HISTORICAL_LOCAL_AUTHORITY", raising=False)
    d = run(local(), AI)
    assert all(t["pct_observed"] for t in d.data["targets"])
    ai2 = {"status": "success", "data": {**AI["data"], "targets": [{"price": 110, "close_percent": 0}, {"price": 120, "close_percent": 100}]}}
    d2 = run(local(), ai2, "BTCUSDT LONG Entry 100 SL 90 TP1 110 TP2 120")
    assert not any(t["pct_observed"] for t in d2.data["targets"])


def test_flag_on_restores_conflict(monkeypatch):
    monkeypatch.setenv("HISTORICAL_LOCAL_AUTHORITY", "1")
    loc = local({"asset": "BTCUSDT", "side": "SHORT", "entry": 99, "stop_loss": 95, "targets": [{"price": 80, "close_percent": 100, "pct_observed": True}]})
    d = run(loc, AI)
    assert d.failure_class == "AI_LOCAL_CONFLICT"
