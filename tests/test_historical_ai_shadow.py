"""SHADOW mode: default OFF, observation only, never raises, merge-only storage, retry on provider limits."""
import asyncio
import json
import logging

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from capitalguard.application.services import historical_ai_shadow as sh
from capitalguard.application.services.historical_ai_routing import AiProviderError
from capitalguard.application.services.historical_parser_service import HistoricalParserService
from capitalguard.application.services.parsing_service import ParsingService
from capitalguard.infrastructure.db.models import HistoricalForwardReceipt
from capitalguard.infrastructure.db.repository import ParsingRepository
from capitalguard.interfaces.telegram import historical_forwarding_handler as h

PARSER = HistoricalParserService(ParsingService(ParsingRepository))
BARE = "BTCUSDT LONG\nEntry: 100\nSL: 90\nTP1: 110 30%\nTP2: 120 70%"


def _reply(p=(30, 70)):
    return {"status": "success", "data": {"asset": "BTCUSDT", "side": "LONG", "entry": 100, "stop_loss": 90,
            "targets": [{"price": 110, "close_percent": p[0]}, {"price": 120, "close_percent": p[1]}]}}


class Seq:
    def __init__(self, *items):
        self.items, self.calls = list(items), 0

    async def __call__(self, text):
        self.calls += 1
        item = self.items.pop(0) if len(self.items) > 1 else self.items[0]
        if isinstance(item, Exception):
            raise item
        return item


@pytest.mark.parametrize("value,expected", [(None, False), ("", False), ("OFF", False), ("off", False), ("shadow", False),
                                            ("RESTRICTED", False), ("SHADOW", True), (" SHADOW ", True)])
def test_mode_default_off_only_exact_shadow_activates(monkeypatch, value, expected):
    monkeypatch.delenv(sh.MODE_ENV, raising=False)
    if value is not None:
        monkeypatch.setenv(sh.MODE_ENV, value)
    assert sh.shadow_enabled() is expected


def test_retry_recovers_from_provider_limit_then_returns_usable_reply():
    call = Seq(AiProviderError("http_error"), {"status": "error", "error_code": "provider_rate_limited"}, _reply())
    out = asyncio.run(sh.with_retry(call, (0, 0))("t"))
    assert out["status"] == "success" and call.calls == 3


def test_retry_is_bounded_and_reraises_last_provider_error():
    call = Seq(AiProviderError("http_error"))
    with pytest.raises(AiProviderError):
        asyncio.run(sh.with_retry(call, (0, 0))("t"))
    assert call.calls == 3


def test_retry_returns_persistent_error_reply_after_bound_and_does_not_retry_no_signal():
    call = Seq({"status": "error", "error_code": "provider_unavailable"})
    out = asyncio.run(sh.with_retry(call, (0, 0))("t"))
    assert out["error_code"] == "provider_unavailable" and call.calls == 3
    nosig = Seq({"status": "error", "error_code": "no_signal"})
    asyncio.run(sh.with_retry(nosig, (0, 0))("t"))
    assert nosig.calls == 1


def test_run_shadow_builds_record_without_touching_local_or_text():
    local = PARSER.parse(BARE)
    before = json.dumps(local.data, default=str, sort_keys=True)
    record = asyncio.run(sh.run_shadow(local, BARE, Seq(_reply()), retry_delays=(0,)))
    assert record["mode"] == "SHADOW" and record["resolution"] == "RESOLVED"
    assert json.dumps(local.data, default=str, sort_keys=True) == before
    assert "Entry: 100" not in json.dumps(record)


def test_run_shadow_conflict_is_recorded_unresolved_not_silent():
    record = asyncio.run(sh.run_shadow(PARSER.parse(BARE), BARE, Seq(_reply((50, 50))), retry_delays=(0,)))
    assert record["resolution"] == "UNRESOLVED" and "close_percent_unbound" in record["conflicts"]


def test_run_shadow_provider_failure_is_recorded_as_failure_class():
    record = asyncio.run(sh.run_shadow(PARSER.parse(BARE), BARE, Seq(AiProviderError("transport")), retry_delays=(0,)))
    assert record["resolution"] == "UNRESOLVED" and record["failure_class"] == "AiProviderError"


def test_run_shadow_never_raises_and_logs_type_only(caplog):
    class Boom(Exception):
        pass

    async def bad(text):
        raise Boom("SECRET-PROVIDER-TEXT")

    caplog.set_level(logging.WARNING)
    assert asyncio.run(sh.run_shadow(PARSER.parse(BARE), BARE, bad, retry_delays=(0,))) is None
    assert "Boom" in caplog.text and "SECRET-PROVIDER-TEXT" not in caplog.text
    assert asyncio.run(sh.run_shadow(PARSER.parse(BARE), BARE, None)) is None


def _session():
    engine = create_engine("sqlite://")
    HistoricalForwardReceipt.__table__.create(engine)
    return sessionmaker(bind=engine)()


def _receipt(session, metadata):
    row = HistoricalForwardReceipt(**{c.name: _default(c) for c in HistoricalForwardReceipt.__table__.columns if not c.nullable and c.default is None and c.server_default is None and not c.primary_key})
    row.metadata_json = metadata
    session.add(row)
    session.flush()
    return row.id


def _default(col):
    t = str(col.type).upper()
    return 1 if "INT" in t else ("x" if ("CHAR" in t or "TEXT" in t or "STRING" in t) else __import__("datetime").datetime(2026, 1, 1))


def test_store_is_merge_only_and_never_overwrites():
    s = _session()
    rid = _receipt(s, {"semantic_projection": {"k": 1}})
    assert sh.store_record(s, rid, {"version": "v", "n": 1}, HistoricalForwardReceipt) == sh.WRITTEN
    row = s.get(HistoricalForwardReceipt, rid)
    assert row.metadata_json["semantic_projection"] == {"k": 1} and row.metadata_json["ai_routing"]["n"] == 1
    assert sh.store_record(s, rid, {"version": "v", "n": 2}, HistoricalForwardReceipt) == sh.EXISTS
    assert s.get(HistoricalForwardReceipt, rid).metadata_json["ai_routing"]["n"] == 1


def test_store_missing_receipt_returns_false_and_error_logs_type_only(caplog):
    s = _session()
    assert sh.store_record(s, 999, {"x": 1}, HistoricalForwardReceipt) == sh.MISSING
    caplog.set_level(logging.WARNING)
    assert sh.store_record(object(), 1, {"x": 1}, HistoricalForwardReceipt) == sh.ERROR
    assert "error_type=" in caplog.text


def test_spawn_is_noop_when_off_or_unconfigured(monkeypatch):
    called = []

    async def fake(*a):
        called.append(a)

    monkeypatch.setattr(h, "_shadow_ai_routing", fake)
    local = PARSER.parse(BARE)
    rec = type("R", (), {"id": 5})()

    async def go(env, url, text=BARE, loc=local, receipt=rec):
        if env is None:
            monkeypatch.delenv(sh.MODE_ENV, raising=False)
        else:
            monkeypatch.setenv(sh.MODE_ENV, env)
        h._spawn_shadow(receipt, text, loc, url, 1)
        await asyncio.sleep(0)
        await asyncio.sleep(0)

    for args in [(None, "http://x"), ("OFF", "http://x"), ("SHADOW", None), ("SHADOW", "http://x", ""), ("SHADOW", "http://x", BARE, None),
                 ("SHADOW", "http://x", BARE, local, type("R", (), {"id": None})())]:
        asyncio.run(go(*args))
    assert called == []
    asyncio.run(go("SHADOW", "http://x"))
    assert len(called) == 1 and called[0][0] == 5


def test_shadow_task_swallows_any_failure(monkeypatch, caplog):
    async def boom(*a, **k):
        raise RuntimeError("PROVIDER-SECRET")

    monkeypatch.setattr(h, "run_shadow", boom)
    caplog.set_level(logging.WARNING)
    asyncio.run(h._shadow_ai_routing(1, BARE, PARSER.parse(BARE), "http://x", 1))
    assert "RuntimeError" in caplog.text and "PROVIDER-SECRET" not in caplog.text


def test_handler_decision_path_still_uses_route_text_and_shadow_is_after_staging():
    import inspect
    src = inspect.getsource(h.direct_historical_forward_handler)
    # default path is still route_text; AI-first is reachable only behind ai_first_live() (behavior tested below)
    assert "decision = await route_text(" in src and src.index("if ai_first_live() and ai_url:") < src.index("decision = await route_text(")
    assert src.index("stage_direct_message") < src.index("_spawn_shadow(") < src.index("run_once(")


def _patch_store_env(monkeypatch, results, sleeps):
    async def fast_run(*a, **k):
        return {"version": "v"}

    seen = []

    def fake_once(rid, record):
        seen.append(rid)
        return next(results)

    async def fake_sleep(d):
        sleeps.append(d)

    monkeypatch.setattr(h, "run_shadow", fast_run)
    monkeypatch.setattr(h, "_shadow_store_once", fake_once)
    monkeypatch.setattr(h.asyncio, "sleep", fake_sleep)
    return seen


def test_store_retries_only_while_missing_then_stops_on_written(monkeypatch):
    sleeps = []
    seen = _patch_store_env(monkeypatch, iter([sh.MISSING, sh.MISSING, sh.WRITTEN]), sleeps)
    asyncio.run(h._shadow_ai_routing(7, BARE, PARSER.parse(BARE), "http://x", 1))
    assert seen == [7, 7, 7] and sleeps == list(sh.STORE_RETRY_DELAYS[:2])


@pytest.mark.parametrize("stop", [sh.EXISTS, sh.ERROR, sh.WRITTEN])
def test_store_does_not_retry_on_exists_error_or_written(monkeypatch, stop):
    seen = _patch_store_env(monkeypatch, iter([stop, sh.MISSING]), [])
    asyncio.run(h._shadow_ai_routing(7, BARE, PARSER.parse(BARE), "http://x", 1))
    assert seen == [7]


def test_store_abandons_after_schedule_with_one_type_only_log_and_covers_30_seconds(monkeypatch, caplog):
    sleeps = []
    seen = _patch_store_env(monkeypatch, iter([sh.MISSING] * 50), sleeps)
    caplog.set_level(logging.WARNING)
    asyncio.run(h._shadow_ai_routing(7, BARE, PARSER.parse(BARE), "http://x", 1))
    assert len(seen) == 1 + len(sh.STORE_RETRY_DELAYS) and sum(sleeps) >= 30
    assert caplog.text.count("abandoned") == 1 and "ReceiptNotVisible" in caplog.text


def test_db_work_runs_off_the_event_loop_thread(monkeypatch):
    import threading
    where = {}

    async def fast_run(*a, **k):
        return {"version": "v"}

    def once(rid, record):
        where["t"] = threading.get_ident()
        return sh.WRITTEN

    monkeypatch.setattr(h, "run_shadow", fast_run)
    monkeypatch.setattr(h, "_shadow_store_once", once)

    async def go():
        where["loop"] = threading.get_ident()
        await h._shadow_ai_routing(1, BARE, PARSER.parse(BARE), "http://x", 1)

    asyncio.run(go())
    assert where["t"] != where["loop"]


def test_uncommitted_receipt_is_invisible_then_written_after_commit(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path}/t.db")
    HistoricalForwardReceipt.__table__.create(engine)
    Sess = sessionmaker(bind=engine)
    a, b = Sess(), Sess()
    rid = _receipt(a, {"semantic_projection": {"k": 1}})  # flushed, NOT committed
    assert sh.store_record(b, rid, {"version": "v"}, HistoricalForwardReceipt) == sh.MISSING
    b.rollback()
    a.commit()
    assert sh.store_record(b, rid, {"version": "v"}, HistoricalForwardReceipt) == sh.WRITTEN
    b.commit()
    assert Sess().get(HistoricalForwardReceipt, rid).metadata_json["semantic_projection"] == {"k": 1}


def test_shadow_calls_are_serialized_never_parallel():
    state = {"now": 0, "max": 0}

    async def slow(text):
        state["now"] += 1
        state["max"] = max(state["max"], state["now"])
        await asyncio.sleep(0.02)
        state["now"] -= 1
        return _reply()

    async def go():
        local = PARSER.parse(BARE)
        return await asyncio.gather(*[sh.run_shadow(local, BARE, slow, retry_delays=(0,)) for _ in range(5)])

    out = asyncio.run(go())
    assert all(r["resolution"] == "RESOLVED" for r in out) and state["max"] == 1


@pytest.mark.parametrize("cls,expected", [("AiProviderError", True), ("AI_DEADLINE", True), ("BAD_REPLY", True),
                                          ("AI_PROVIDER_RATE_LIMITED", True), ("AI_PROVIDER_UNAVAILABLE", True),
                                          ("AI_NO_SIGNAL", False), ("AI_INCONSISTENT_DATA", False), (None, False)])
def test_shadow_skipped_right_after_live_provider_limit(monkeypatch, cls, expected):
    monkeypatch.setenv(sh.MODE_ENV, "SHADOW")
    called = []

    async def fake(*a):
        called.append(a)

    monkeypatch.setattr(h, "_shadow_ai_routing", fake)
    decision = type("D", (), {"failure_class": cls, "outcome": "LOCAL_KEPT"})()
    rec = type("R", (), {"id": 5})()

    async def go():
        h._spawn_shadow(rec, BARE, PARSER.parse(BARE), "http://x", 1, decision)
        await asyncio.sleep(0)
        await asyncio.sleep(0)

    asyncio.run(go())
    assert (called == []) is expected


def test_shadow_module_never_selects_a_model_or_provider():
    import inspect
    src = inspect.getsource(sh)
    for name in ("AI_MODEL_ROUTES", "AI_PROVIDER_ORDER", "LLM_MODEL", "LLM_API_KEY", "openrouter", "huggingface", "fal", "nvidia"):
        assert name not in src.replace("fallback", "")
    calls = []

    async def spy(text):
        calls.append(text)
        return _reply()

    asyncio.run(sh.run_shadow(PARSER.parse(BARE), BARE, spy, retry_delays=(0,)))
    assert calls == [BARE]  # the only outbound call is the injected one (the live ai-service route)


# ---- end to end through the real handler: OFF and SHADOW are indistinguishable to staging, reply and jobs ----
def _run_handler(monkeypatch, mode, failure_class=None, decision_override=None, store_result="WRITTEN"):
    import inspect
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from capitalguard.application.services.historical_ai_routing import RoutingDecision, LOCAL_PARSED

    raw = inspect.unwrap(h.direct_historical_forward_handler)
    local_probe = PARSER.parse(BARE)
    decision = RoutingDecision(LOCAL_PARSED, True, "PARSED", local_probe.parser_path, local_probe.data, failure_class)
    if decision_override is not None:
        decision = decision_override
    rec = {"staged": [], "replies": [], "jobs": [], "shadow": [], "materialized": 0}

    async def route(local, text, ai_call):
        return decision

    class Fake:
        def discover_source(self, session, **kw):
            return SimpleNamespace(id=1)

        def start_or_reuse_auto_batch(self, session, **kw):
            return SimpleNamespace(id=11)

        def stage_direct_message(self, session, **kw):
            rec["staged"].append({k: v for k, v in kw.items() if k != "message"} | {"text": kw["message"].raw_text})
            r = SimpleNamespace(id=21, validation_status="STAGED", metadata_json={})
            rec["receipt"] = r
            return r

    async def materialize(*a, **k):
        rec["materialized"] += 1

    async def fake_shadow(*a):
        rec["shadow"].append(a[:2])

    rec["ai_first_calls"] = []
    rec["live_records"] = []

    async def route_ai_first(local, text, ai_call, *a, **k):
        rec["ai_first_calls"].append(ai_call is not None)
        return decision

    def fake_store(session, receipt_id, record, model):
        rec["live_records"].append((receipt_id, record))
        return store_result

    async def reply_text(text, **k):
        rec["replies"].append(text)
        return SimpleNamespace(message_id=5)

    class JQ:
        def get_jobs_by_name(self, n):
            return []

        def run_once(self, cb, **kw):
            rec["jobs"].append((cb.__name__, kw["when"], kw["data"], kw["name"]))

    monkeypatch.setattr(h, "route_text", route)
    monkeypatch.setattr(h, "route_text_ai_first", route_ai_first)
    monkeypatch.setattr(h, "store_record", fake_store)
    monkeypatch.setattr(h, "FrictionlessIngestionService", Fake)
    monkeypatch.setattr(h, "_materialize_historical_content", materialize)
    monkeypatch.setattr(h, "_shadow_ai_routing", fake_shadow)
    rec["http_kwargs"] = []

    def fake_http(url, uid, **k):
        rec["http_kwargs"].append(k)
        return None
    monkeypatch.setattr(h, "make_http_ai_call", fake_http)
    monkeypatch.setenv("AI_SERVICE_URL", "http://ai.internal")
    monkeypatch.delenv(sh.MODE_ENV, raising=False)
    if mode:
        monkeypatch.setenv(sh.MODE_ENV, mode)
    origin_chat = SimpleNamespace(id=-100123, title="Test", username="test")
    origin = type("MessageOriginChannel", (), {})()
    origin.chat, origin.date, origin.message_id, origin.author_signature = origin_chat, datetime(2026, 8, 19, tzinfo=timezone.utc), 77, None
    message = SimpleNamespace(chat_id=500, message_id=700, text=BARE, caption=None, date=datetime(2026, 8, 20, tzinfo=timezone.utc),
                              edit_date=None, reply_to_message=None, photo=[], forward_origin=origin, reply_text=reply_text,
                              from_user=SimpleNamespace(id=9))
    update = SimpleNamespace(message=message, effective_chat=SimpleNamespace(type="private"))
    context = SimpleNamespace(user_data={}, job_queue=JQ())

    async def go():
        await raw(update, context, db_session=object(), db_user=SimpleNamespace(id=3))
        await asyncio.sleep(0)
        await asyncio.sleep(0)

    asyncio.run(go())
    return rec, context.user_data


def test_off_and_shadow_are_identical_for_staging_reply_and_jobs_and_shadow_fires_once(monkeypatch):
    off, off_ud = _run_handler(monkeypatch, None)
    explicit_off, _ = _run_handler(monkeypatch, "OFF")
    on, on_ud = _run_handler(monkeypatch, "SHADOW")
    strip = lambda r: {k: r[k] for k in ("staged", "replies", "jobs", "materialized")}
    assert strip(off) == strip(explicit_off) == strip(on) and off_ud == on_ud
    assert len(on["staged"]) == 1 and on["staged"][0]["text"] == BARE
    assert off["shadow"] == [] and explicit_off["shadow"] == []
    assert on["shadow"] == [(21, BARE)]  # ai_url and local really are assigned: shadow fires with the staged receipt id


def test_handler_skips_shadow_when_the_live_call_just_hit_a_provider_limit(monkeypatch):
    limited, _ = _run_handler(monkeypatch, "SHADOW", failure_class="AI_PROVIDER_RATE_LIMITED")
    assert limited["shadow"] == [] and len(limited["staged"]) == 1
    fine, _ = _run_handler(monkeypatch, "SHADOW", failure_class="AI_NO_SIGNAL")
    assert fine["shadow"] == [(21, BARE)]


def test_ai_first_mode_uses_ai_first_routing_records_contract_and_skips_shadow(monkeypatch):
    off, _ = _run_handler(monkeypatch, None)
    live, _ = _run_handler(monkeypatch, "AI_FIRST")
    assert off["ai_first_calls"] == [] and off["live_records"] == []
    assert live["ai_first_calls"] == [True]  # AI call really is passed
    assert live["http_kwargs"] == [{"ai_only": True}] and off["http_kwargs"] == [{}]  # live AI-first skips regex in ai-service
    assert live["shadow"] == []  # shadow is a different mode
    strip = lambda r: {k: r[k] for k in ("staged", "replies", "jobs", "materialized")}
    assert strip(live) == strip(off)  # staging, reply and jobs unchanged when the decision is the same
    (rid, record), = live["live_records"]
    assert rid == 21 and record["mode"] == "AI_FIRST" and record["contract"]["version"] == "extraction-contract-v1"


def test_ai_first_is_off_for_other_values_and_without_ai_url(monkeypatch):
    for value in ("ai_first", "AI-FIRST", "SHADOW", "OFF", ""):
        rec, _ = _run_handler(monkeypatch, value)
        assert rec["ai_first_calls"] == [], value


def _ai_decision(stop):
    from capitalguard.application.services.historical_ai_routing import RoutingDecision, AI_PARSED
    data = {"asset": "BTCUSDT", "side": "LONG", "entry": "100", "stop_loss": stop,
            "targets": [{"price": "110", "close_percent": 30.0}, {"price": "120", "close_percent": 70.0}]}
    return RoutingDecision(AI_PARSED, True, "PARSED", "ai_service", data)


def test_ai_first_unbound_price_is_staged_incomplete_and_marked_for_review(monkeypatch):
    from capitalguard.application.services.temporal_decision_service import TemporalDecisionService as T
    bad, _ = _run_handler(monkeypatch, "AI_FIRST", decision_override=_ai_decision("85"))  # 85 is not in the message
    good, _ = _run_handler(monkeypatch, "AI_FIRST", decision_override=_ai_decision("90"))
    (g_rid, g_rec), = good["live_records"]
    (b_rid, b_rec), = bad["live_records"]
    assert g_rec["needs_review"] is False and g_rec["gate"]["applied"] is False
    assert b_rec["needs_review"] is True and b_rec["gate"] == {"applied": True, "unverified": ["stop_loss"]}
    assert len(bad["staged"]) == 1


def test_ai_first_record_write_failure_fails_closed(monkeypatch):
    rec, _ = _run_handler(monkeypatch, "AI_FIRST", decision_override=_ai_decision("90"), store_result="ERROR")
    assert len(rec["staged"]) == 1  # staging is not blocked
    assert rec["receipt"].metadata_json.get("needs_review") is True
    ok, _ = _run_handler(monkeypatch, "AI_FIRST", decision_override=_ai_decision("90"))
    assert not ok["receipt"].metadata_json.get("needs_review")


def test_receipt_needs_review_reads_record_and_flag():
    from types import SimpleNamespace
    class S:
        def __init__(self, md): self.md = md
        def get(self, model, rid): return SimpleNamespace(metadata_json=self.md)
    f = h._receipt_needs_review
    assert f(S({"needs_review": True}), 1) is True
    assert f(S({"ai_routing": {"mode": "AI_FIRST", "needs_review": True}}), 1) is True
    assert f(S({"ai_routing": {"mode": "AI_FIRST", "needs_review": False}}), 1) is False
    assert f(S({"ai_routing": {"mode": "SHADOW", "needs_review": True}}), 1) is False
    assert f(S({}), 1) is False and f(S({}), None) is False


def test_cards_show_review_line_only_when_flagged():
    from capitalguard.interfaces.telegram import presentation_adapter as pa
    cand = {"asset": "BTCUSDT", "side": "LONG", "entry": "100", "stop_loss": "90", "targets": [{"price": "110", "percentage": 100}]}
    assert "تحتاج مراجعة" in pa.build_single_result_card(cand, needs_review=True).text
    assert "تحتاج مراجعة" not in pa.build_single_result_card(cand).text
    summary = {"total_records": 1, "complete_records": 1, "incomplete_records": 0}
    assert "تحتاج مراجعة" in pa.build_batch_summary(summary, extracted_items=[dict(cand, _needs_review=True)]).text
    assert "تحتاج مراجعة" not in pa.build_batch_summary(summary, extracted_items=[cand]).text


def _finalize_card_needs_review(monkeypatch, receipt_md):
    import asyncio
    from contextlib import contextmanager
    from types import SimpleNamespace

    class Session:
        def get(self, model, rid):
            if model is h.HistoricalForwardReceipt:
                return SimpleNamespace(metadata_json=receipt_md)
            return SimpleNamespace(metadata_json={})

    @contextmanager
    def scope():
        yield Session()

    record = {"raw_text": BARE, "metadata": {"forwarding_receipt_id": 5, "validation_status": "STAGED"}}
    preview = SimpleNamespace(manifest={"records": [record]}, total_records=1, rejected_records=0, duplicate_records=0)

    class Ingest:
        def preview(self, session, batch_id):
            return preview

    class Fwd:
        def auto_progress_canonical_batch(self, session, batch_id):
            return {"status": "PENDING", "items": []}

    seen = {}

    def spy_card(data, **kw):
        seen["needs_review"] = kw.get("needs_review")
        return SimpleNamespace(text="t", reply_markup=None)

    async def send(*a, **k):
        return True

    monkeypatch.setattr(h, "session_scope", scope)
    monkeypatch.setattr(h, "FrictionlessIngestionService", Ingest)
    monkeypatch.setattr(h, "HistoricalForwardingService", Fwd)
    monkeypatch.setattr(h, "build_single_result_card", spy_card)
    monkeypatch.setattr(h, "_label_possible_duplicates", lambda *a, **k: None)
    monkeypatch.setattr(h, "_send_historical_html", send)
    monkeypatch.setattr(h, "_safe_edit_historical_message", send)
    ctx = SimpleNamespace(job=SimpleNamespace(data={"batch_id": 1, "chat_id": 2}), user_data={}, bot=SimpleNamespace())
    asyncio.run(h._finalize_auto_batch_job(ctx))
    return seen


def test_finalize_passes_receipt_review_flag_to_card(monkeypatch):
    assert _finalize_card_needs_review(monkeypatch, {"needs_review": True}) == {"needs_review": True}
    assert _finalize_card_needs_review(monkeypatch, {}) == {"needs_review": False}


def test_card_says_close_split_not_stated_only_when_parser_defaulted():
    from capitalguard.interfaces.telegram import presentation_adapter as pa
    def card(tp):
        return pa.build_single_result_card({"asset": "BTCUSDT", "side": "LONG", "entry": "100", "stop_loss": "90", "targets": tp}).text
    default = [{"price": "110", "close_percent": 0.0, "pct_observed": False}, {"price": "120", "close_percent": 100.0, "pct_observed": False}]
    stated = [{"price": "110", "close_percent": 50.0, "pct_observed": True}, {"price": "120", "close_percent": 50.0, "pct_observed": True}]
    assert "غير مؤكدة" in card(default)
    assert "غير مؤكدة" not in card(stated)
    assert "غير مؤكدة" not in card([{"price": "110", "pct_observed": False}])  # a single target has no split
    assert "غير مؤكدة" not in card([{"price": "110"}, {"price": "120"}])  # unknown flag is not claimed


import pytest as _pt


@_pt.fixture(autouse=True)
def _legacy_local_authority(monkeypatch):
    """These tests pin the legacy local-authority behaviour, now behind HISTORICAL_LOCAL_AUTHORITY (default off)."""
    monkeypatch.setenv("HISTORICAL_LOCAL_AUTHORITY", "1")


# --- stuck-receipt marker: a provider-limited skip leaves a retryable marker (forward only) ---
def _spawn_with(meta, cls):
    rec = type("R", (), {"id": 5, "metadata_json": meta})()
    decision = type("D", (), {"failure_class": cls, "outcome": "LOCAL_KEPT"})()

    async def go():
        h._spawn_shadow(rec, BARE, PARSER.parse(BARE), "http://x", 1, decision)
        await asyncio.sleep(0)

    asyncio.run(go())
    return rec


def test_provider_limit_skip_writes_text_retry_marker(monkeypatch):
    monkeypatch.setenv(sh.MODE_ENV, "SHADOW")
    rec = _spawn_with({"intake_mode": "DIRECT_AUTO"}, "AI_PROVIDER_UNAVAILABLE")
    assert rec.metadata_json["ai_read_failure"] == {"class": "provider_unavailable", "kind": "TEXT"}
    assert rec.metadata_json["intake_mode"] == "DIRECT_AUTO"
    from capitalguard.interfaces.telegram import historical_receipt_retry as rr
    assert rr.failure_kind(rec.metadata_json) == "TEXT"


def test_successful_read_is_never_marked_failed(monkeypatch):
    monkeypatch.setenv(sh.MODE_ENV, "SHADOW")
    rec = _spawn_with({"intake_mode": "DIRECT_AUTO"}, None)
    assert "ai_read_failure" not in rec.metadata_json
    rec = _spawn_with({"intake_mode": "DIRECT_AUTO"}, "AI_NO_SIGNAL")
    assert "ai_read_failure" not in rec.metadata_json


def test_existing_record_or_marker_is_not_touched(monkeypatch):
    monkeypatch.setenv(sh.MODE_ENV, "SHADOW")
    meta = {"ai_routing": {"failure_class": None}}
    assert _spawn_with(dict(meta), "AiProviderError").metadata_json == meta
    meta2 = {"ai_read_failure": {"class": "provider_rate_limited"}}
    assert _spawn_with(dict(meta2), "AiProviderError").metadata_json == meta2


def test_marker_ignored_once_a_record_exists_and_old_receipts_unchanged():
    from capitalguard.interfaces.telegram import historical_receipt_retry as rr
    marker = {"class": "provider_unavailable", "kind": "TEXT"}
    assert rr.failure_kind({"ai_read_failure": marker, "ai_routing": {"failure_class": None}}) is None
    assert rr.failure_kind({"intake_mode": "DIRECT_AUTO"}) is None  # an old receipt with no marker stays out
    assert rr.failure_kind({"ai_read_failure": {"class": "provider_unavailable"}}) == "IMAGE"
