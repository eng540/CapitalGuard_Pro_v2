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


def test_ai_failure_uses_labelled_local_fallback(monkeypatch):
    monkeypatch.delenv("HISTORICAL_LOCAL_AUTHORITY", raising=False)
    loc = local({"asset": "BTCUSDT", "side": "LONG", "entry": 100, "stop_loss": 90, "targets": [{"price": 110, "close_percent": 100}]})
    d = run(loc, r.AiProviderError("transport"))
    assert d.outcome == r.LOCAL_PARSED and d.failure_class == "AiProviderError" and d.stage
    assert run(local(None, "UNPARSED"), r.AiProviderError("transport")).outcome == r.PROVIDER_FAILURE


def test_ai_no_signal_is_not_overridden_by_local(monkeypatch):
    monkeypatch.delenv("HISTORICAL_LOCAL_AUTHORITY", raising=False)
    loc = local({"asset": "BTCUSDT", "side": "LONG", "entry": 100, "stop_loss": 90, "targets": [{"price": 110, "close_percent": 100}]})
    d = run(loc, {"status": "success", "data": None})
    assert d.outcome == r.NON_SIGNAL and d.data == {}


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


def _conflicting_local():
    return local({"asset": "BTCUSDT", "side": "SHORT", "entry": 99, "stop_loss": 95,
                  "targets": [{"price": 80, "close_percent": 100, "pct_observed": True}], "unbound_pct_tokens": [33.0, 67.0]})


def test_record_and_gate_have_no_conflict_or_review_from_local(monkeypatch):
    from capitalguard.application.services.historical_ai_routing_record import build_routing_record, needs_review
    from capitalguard.application.services.historical_ai_shadow import gate_ai_decision, live_record
    from capitalguard.application.services.historical_ai_first_adapter import blockers
    monkeypatch.delenv("HISTORICAL_LOCAL_AUTHORITY", raising=False)
    loc = _conflicting_local()
    d = run(loc, AI)
    d2, contract = gate_ai_decision(d, TEXT, loc)
    assert d2.outcome == r.AI_PARSED
    rec = build_routing_record(d2, raw_text=TEXT, local_data=loc.data)
    assert rec["conflicts"] == [] and rec["resolution"] == "RESOLVED" and not needs_review(rec)
    assert not any(p in ("MODEL_INFERRED", "UNKNOWN_PROVENANCE") for p in rec["allocation_provenance"])
    live = live_record(d2, TEXT, loc, None, contract)
    assert live["needs_review"] is False
    assert contract["conflicting"] == []


def test_empty_targets_and_none_percent_do_not_crash():
    assert r._mark_stated_splits({"targets": []}, "x") == {"targets": []}
    out = r._mark_stated_splits({"targets": [{"price": 1, "close_percent": None}, {"price": 2, "close_percent": float("nan")}]}, "x")
    assert not any(t["pct_observed"] for t in out["targets"])


def test_closing_facts_carried_only_when_consistent(monkeypatch):
    monkeypatch.delenv("HISTORICAL_LOCAL_AUTHORITY", raising=False)
    ok = r._carry_closing_facts({"exit_price": 110.0, "reported_pnl_pct": 10.0}, {"side": "LONG", "entry": 100})
    assert ok == {"exit_price": 110.0, "reported_pnl_pct": 10.0}
    assert r._carry_closing_facts({"exit_price": 110.0, "reported_pnl_pct": 10.0}, {"side": "SHORT", "entry": 100}) == {}
    assert r._carry_closing_facts({"reported_pnl_pct": 10.0}, {"side": "LONG", "entry": 100}) == {}
    assert r._carry_closing_facts({"exit_price": -1, "reported_pnl_pct": None}, {"side": "LONG", "entry": 100}) == {}


FULL_LOCAL = {"asset": "BTCUSDT", "side": "LONG", "entry": 100, "stop_loss": 90, "targets": [{"price": 110, "close_percent": 100}]}


@pytest.mark.parametrize("reply", [{"status": "error", "error_code": "something_new"}, {"status": "error", "error_code": "llm_unexpected"}, {"status": "weird"}, {"status": "error"}, {"status": "error", "parser_path_used": "llm"}])
def test_unknown_error_is_failure_not_no_signal(monkeypatch, reply):
    monkeypatch.delenv("HISTORICAL_LOCAL_AUTHORITY", raising=False)
    d = run(local(FULL_LOCAL), reply)
    assert d.outcome == r.LOCAL_PARSED and d.failure_class.startswith("AI_")
    d2 = run(local(None, "UNPARSED"), reply)
    assert d2.outcome == r.PROVIDER_FAILURE


def test_success_with_no_data_is_no_signal(monkeypatch):
    monkeypatch.delenv("HISTORICAL_LOCAL_AUTHORITY", raising=False)
    assert run(local(FULL_LOCAL), {"status": "success", "data": None}).outcome == r.NON_SIGNAL


def test_fallback_is_labelled_and_needs_review(monkeypatch):
    from capitalguard.application.services.historical_ai_routing_record import build_routing_record, needs_review
    from capitalguard.application.services.historical_ai_shadow import live_record
    monkeypatch.delenv("HISTORICAL_LOCAL_AUTHORITY", raising=False)
    loc = local(FULL_LOCAL)
    d = run(loc, r.AiProviderError("transport"))
    rec = build_routing_record(d, raw_text=TEXT, local_data=loc.data)
    assert rec["resolution"] != "RESOLVED" and needs_review(rec) and rec["failure_class"] == "AiProviderError"
    live = live_record(d, TEXT, loc, None, None)
    assert live["needs_review"] is True and live["fallback_used"] is True


def test_retry_is_bounded_with_final_state():
    from capitalguard.application.services import ai_retry_queue as q
    assert isinstance(q.MAX_ATTEMPTS, int) and 0 < q.MAX_ATTEMPTS <= 1000
    assert q.EXHAUSTED and q.ABANDONED


def test_default_and_stated_allocations_need_no_review(monkeypatch):
    from capitalguard.application.services.historical_ai_routing_record import build_routing_record, needs_review
    from capitalguard.application.services.historical_ai_shadow import gate_ai_decision
    monkeypatch.delenv("HISTORICAL_LOCAL_AUTHORITY", raising=False)
    txt0 = "BTCUSDT LONG\nEntry: 100\nSL: 90\nTP1 110\nTP2 120"
    ai0 = {"status": "success", "data": {**AI["data"], "targets": [{"price": 110, "close_percent": 0}, {"price": 120, "close_percent": 100}]}}
    for txt, reply, stated in ((txt0, ai0, False), (TEXT, AI, True)):
        d, _ = gate_ai_decision(run(local(), reply, txt), txt, local())
        rec = build_routing_record(d, raw_text=txt, local_data={})
        assert not needs_review(rec) and rec["conflicts"] == []
        assert all(t.get("pct_observed") is stated for t in d.data["targets"])


@pytest.mark.parametrize("reply", [
    {"status": "error", "error": "Could not recognize a valid trade signal.", "parser_path_used": "failed", "error_code": None},
    {"status": "error", "error": "no signal", "parser_path_used": "failed"},
    {"status": "error", "error": "x", "parser_path_used": "failed", "error_code": ""},
    {"status": "error", "error_code": "no_signal"},
])
def test_real_service_no_signal_shapes_end_non_signal_once(monkeypatch, reply):
    monkeypatch.delenv("HISTORICAL_LOCAL_AUTHORITY", raising=False)
    d = run(local(None, "UNPARSED"), reply, "TEST ONLY hello everyone")
    assert d.outcome == r.NON_SIGNAL and d.data == {} and not d.stage
    assert d.failure_class not in __import__("capitalguard.interfaces.telegram.historical_ai_retry", fromlist=["x"]).TRANSIENT_CLASSES
