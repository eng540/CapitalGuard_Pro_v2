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
    assert sh.store_record(s, rid, {"version": "v", "n": 1}, HistoricalForwardReceipt) is True
    row = s.get(HistoricalForwardReceipt, rid)
    assert row.metadata_json["semantic_projection"] == {"k": 1} and row.metadata_json["ai_routing"]["n"] == 1
    assert sh.store_record(s, rid, {"version": "v", "n": 2}, HistoricalForwardReceipt) is False
    assert s.get(HistoricalForwardReceipt, rid).metadata_json["ai_routing"]["n"] == 1


def test_store_missing_receipt_returns_false_and_error_logs_type_only(caplog):
    s = _session()
    assert sh.store_record(s, 999, {"x": 1}, HistoricalForwardReceipt) is False
    caplog.set_level(logging.WARNING)
    assert sh.store_record(object(), 1, {"x": 1}, HistoricalForwardReceipt) is False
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
    assert "decision = await route_text(" in src and "route_text_ai_first" not in src
    assert src.index("stage_direct_message") < src.index("_spawn_shadow(") < src.index("run_once(")


def test_shadow_task_retries_store_until_receipt_is_committed(monkeypatch):
    import contextlib
    results = iter([False, False, True])
    seen = []

    async def fast_run(*a, **k):
        return {"version": "v"}

    @contextlib.contextmanager
    def scope():
        yield object()

    def fake_store(session, rid, record, model):
        seen.append(rid)
        return next(results)

    async def nosleep(_):
        return None

    monkeypatch.setattr(h, "run_shadow", fast_run)
    monkeypatch.setattr(h, "session_scope", scope)
    monkeypatch.setattr(h, "store_record", fake_store)
    monkeypatch.setattr(h.asyncio, "sleep", nosleep)
    asyncio.run(h._shadow_ai_routing(7, BARE, PARSER.parse(BARE), "http://x", 1))
    assert seen == [7, 7, 7]
