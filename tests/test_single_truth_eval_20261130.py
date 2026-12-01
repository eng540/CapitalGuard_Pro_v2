import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from capitalguard.application.services import single_truth_eval as ev
from capitalguard.application.services import single_truth_extraction as S
from capitalguard.interfaces.telegram import admin_commands as ac
from tests.test_single_truth_extraction_20261130 import TEXT, good


def test_evaluate_counts_and_never_touches_other_readers():
    replies = {"a": [good()], "b": [good(entries=[])] * 3, "c": [S.AiProviderError("x")] * 3}

    async def call(text, fb):
        r = replies[call.cur].pop(0)
        if isinstance(r, Exception):
            raise r
        return r
    out = []
    async def go():
        for k in "abc":
            call.cur = k
            out.append((await ev.evaluate([{"id": k, "text": TEXT}], ai_call=call, provider_backoff=(0,)))["results"][0])
    asyncio.run(go())
    assert [o["status"] for o in out] == ["READ", "NEEDS_REVIEW", "PENDING"]
    assert out[2]["error"] == "x"
    assert out[1]["failures"] and out[1]["attempts"] == 3
    assert "evidence" not in str(out[0]["reading"]["entries"])


def test_empty_text_is_skipped_and_summary_counts():
    async def call(t, f):
        return good()
    r = asyncio.run(ev.evaluate([{"id": "1", "text": TEXT}, {"id": "2", "text": ""}], ai_call=call))
    assert r["summary"]["status"] == {"READ": 1, "SKIPPED_EMPTY": 1} and r["summary"]["first_try_read"] == 1


def _client(status, body):
    return httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(status, json=body)))


def test_call_reader_maps_disabled_provider_and_malformed(monkeypatch):
    monkeypatch.setenv("AI_SERVICE_URL", "http://ai:8001/ai/parse")
    assert ev._url() == "http://ai:8001/ai/read_signal"
    with pytest.raises(ev.ReaderDisabled):
        asyncio.run(ev.call_reader("x", None, _client(404, {})))
    with pytest.raises(S.AiProviderError):
        asyncio.run(ev.call_reader("x", None, _client(503, {})))
    with pytest.raises(S.AiProviderError):
        asyncio.run(ev.call_reader("x", None, _client(200, {"status": "provider_error"})))
    assert asyncio.run(ev.call_reader("x", None, _client(200, {"status": "ok", "reply": {"a": 1}}))) == {"a": 1}
    with pytest.raises(S.AiProviderError):
        asyncio.run(ev.call_reader("x", None, None)) if not monkeypatch.delenv("AI_SERVICE_URL") else None


class Msg:
    def __init__(self, text=None):
        self.sent = []
        self.document = None
        self.reply_to_message = SimpleNamespace(text=text) if text else None

    async def reply_text(self, t, **kw):
        self.sent.append(t)

    async def reply_document(self, **kw):
        self.sent.append("DOC")


def _upd(chat, msg):
    return SimpleNamespace(effective_chat=SimpleNamespace(id=chat, type="private"), message=msg)


def test_command_is_admin_only(monkeypatch):
    monkeypatch.setattr(ac.settings, "TELEGRAM_ADMIN_CHAT_ID", "1", raising=False)
    m = Msg()
    asyncio.run(ac.extract_eval_cmd(_upd(2, m), SimpleNamespace(args=["hello"])))
    assert m.sent == []


def test_command_runs_in_background_and_one_at_a_time(monkeypatch):
    monkeypatch.setattr(ac.settings, "TELEGRAM_ADMIN_CHAT_ID", "1", raising=False)
    async def fake(items, **kw):
        await asyncio.sleep(0.05)
        return {"results": [], "summary": {"total": len(items)}}
    monkeypatch.setattr(ev, "evaluate", fake)
    async def go():
        m1, m2 = Msg(), Msg()
        await asyncio.gather(ac.extract_eval_cmd(_upd(1, m1), SimpleNamespace(args=["a", "b"])), ac.extract_eval_cmd(_upd(1, m2), SimpleNamespace(args=["c"])))
        await asyncio.sleep(0.2)
        return m1, m2
    m1, m2 = asyncio.run(go())
    texts = m1.sent + m2.sent
    assert sum("Reading 1" in t for t in texts) == 1 and sum("already running" in t for t in texts) == 1
    assert any("extracteval" in t for t in texts) and "DOC" in texts


def test_disabled_reader_gives_a_clear_reply(monkeypatch):
    monkeypatch.setattr(ac.settings, "TELEGRAM_ADMIN_CHAT_ID", "1", raising=False)
    async def fake(items, **kw):
        raise ev.ReaderDisabled()
    monkeypatch.setattr(ev, "evaluate", fake)
    async def go():
        m = Msg()
        await ac.extract_eval_cmd(_upd(1, m), SimpleNamespace(args=["a b"]))
        await asyncio.sleep(0.1)
        return m
    assert any("disabled" in t for t in asyncio.run(go()).sent)


def test_items_over_cap_are_counted_not_silently_dropped():
    async def fake_read(text, feedback, client=None):
        return {"message_kind": "?"}
    items = [{"id": str(i), "text": "long enough text"} for i in range(ev.MAX_ITEMS + 7)]
    out = asyncio.run(ev.evaluate(items, ai_call=fake_read, max_reasks=0))
    assert out["summary"]["total"] == ev.MAX_ITEMS + 7                      # every input id has a row
    assert out["summary"]["omitted_over_cap"] == 7 and out["summary"]["not_evaluated"] == 7
    assert [r["id"] for r in out["results"] if r["status"] == "NOT_EVALUATED"] == out["summary"]["not_evaluated_ids"]
    assert "NOT evaluated" in ev.format_summary(out["summary"])
    under = asyncio.run(ev.evaluate(items[:10], ai_call=fake_read, max_reasks=0))
    assert "omitted_over_cap" not in under["summary"]


def test_arabic_percent_sign_normalises_to_ascii():
    assert "٪" not in S._norm("هدف 50٪") and "50%" in S._norm("هدف 50٪")


def test_result_lines_are_compact_parseable_and_chunks_stay_under_limit():
    async def call(t, f):
        return good()
    out = asyncio.run(ev.evaluate([{"id": str(i), "text": TEXT} for i in range(50)], ai_call=call))
    chunks = ev.format_result_chunks(out["results"])
    assert all(len(c) <= 3900 for c in chunks) and len(chunks) > 1
    lines = [l for c in chunks for l in c.splitlines()]
    assert len(lines) == 50
    first = json.loads(lines[0])
    assert first["status"] == "READ" and first["kind"] == "SIGNAL" and first["asset"] == "ABCUSDT"
    assert "evidence" not in str(first["entries"])          # compact: values only, no quoted evidence


def test_non_json_200_is_a_transient_provider_error(monkeypatch):
    monkeypatch.setenv("AI_SERVICE_URL", "http://ai:8001/ai/parse")
    transport = httpx.MockTransport(lambda req: httpx.Response(200, text="<html>not json</html>"))

    async def go():
        async with httpx.AsyncClient(transport=transport) as c:
            await ev.call_reader("x", None, c)
    with pytest.raises(S.AiProviderError) as e:
        asyncio.run(go())
    assert str(e.value) == "bad_json" and e.value.transient


def test_run_extract_eval_logs_each_phase_and_delivers(monkeypatch, caplog):
    out = {"summary": {"total": 1, "READ": 1}, "results": [{"id": "a", "status": "READ"}]}
    async def fake(items, **kw):
        return out
    monkeypatch.setattr(ev, "evaluate", fake)
    sent = []

    class M:
        async def reply_text(self, text, do_quote=True):
            sent.append(("text", text))
        async def reply_document(self, document, filename, do_quote=True):
            sent.append(("doc", filename))

    with caplog.at_level("INFO", logger="capitalguard.interfaces.telegram.admin_commands"):
        asyncio.run(ac._run_extract_eval(M(), [{"id": "a", "text": "x"}]))
    assert ("doc", "extracteval_results.json") in sent
    phases = [r.getMessage() for r in caplog.records]
    assert any("started" in p for p in phases) and any("reads done" in p for p in phases)
    assert any("document delivered" in p for p in phases) and any("done" in p for p in phases)


def test_run_extract_eval_delivery_hang_aborts_loudly(monkeypatch, caplog):
    out = {"summary": {"total": 1, "READ": 1}, "results": [{"id": "a", "status": "READ"}]}
    async def fake(items, **kw):
        return out
    monkeypatch.setattr(ev, "evaluate", fake)
    monkeypatch.setattr(ac, "_EVAL_STEP_TIMEOUT", 0.05)
    sent = []

    class M:
        async def reply_text(self, text, do_quote=True):
            sent.append(text)
        async def reply_document(self, document, filename, do_quote=True):
            await asyncio.sleep(60)   # a Telegram call that never returns

    with caplog.at_level("WARNING", logger="capitalguard.interfaces.telegram.admin_commands"):
        asyncio.run(ac._run_extract_eval(M(), [{"id": "a", "text": "x"}]))
    assert any("results document" in r.getMessage() and "timeout" in r.getMessage() for r in caplog.records)
    notice = [t for t in sent if "delivery failed" in t]
    assert notice and "results document" in notice[0] and "Already delivered: summary" in notice[0]


def test_overall_abort_still_delivers_the_partial_results(monkeypatch):
    async def fake(items, sink=None, **kw):
        sink.append({"id": "a", "status": "READ", "attempts": 1, "failures": [], "reading": None, "error": None})
        await asyncio.sleep(60)
    monkeypatch.setattr(ev, "evaluate", fake)
    monkeypatch.setattr(ev, "ITEM_TIMEOUT", 0.05)
    monkeypatch.setattr(ac, "_EVAL_JOB_MARGIN", 0.05)
    sent, docs = [], []

    class M:
        async def reply_text(self, text, do_quote=True):
            sent.append(text)
        async def reply_document(self, document, filename, do_quote=True):
            docs.append(document.read())

    asyncio.run(ac._run_extract_eval(M(), [{"id": "a", "text": "xxxxxx"}, {"id": "b", "text": "yyyyyy"}]))
    assert any('"aborted": "job_timeout"' in t and '"not_evaluated": 1' in t for t in sent) and docs


import asyncio as _aio
import pytest as _pt
from capitalguard.application.services import single_truth_eval as _ev
from capitalguard.application.services import single_truth_extraction as _S


def test_stuck_item_becomes_pending_item_timeout_and_the_run_continues():
    async def call(text, feedback):
        if "STUCK" in text:
            await _aio.sleep(5)
        return {"message_kind": "NOT_SIGNAL"}
    sink = []
    out = _aio.run(_ev.evaluate([{"id": "a", "text": "STUCK message here"}, {"id": "b", "text": "hello there friend"}],
                                ai_call=call, sink=sink, item_timeout=0.2, gate=_S.ProviderGate(min_gap=0)))
    st = {r["id"]: (r["status"], r["error"]) for r in out["results"]}
    assert st["a"] == ("PENDING", "item_timeout") and st["b"][0] != "PENDING" and len(sink) == 2


def test_partial_results_survive_an_overall_abort():
    async def call(text, feedback):
        if "SLOW" in text:
            await _aio.sleep(5)
        return {"message_kind": "NOT_SIGNAL"}
    sink = []
    async def go():
        with _pt.raises(_aio.TimeoutError):
            await _aio.wait_for(_ev.evaluate([{"id": "a", "text": "hello there friend"}, {"id": "b", "text": "SLOW message here"}],
                                             ai_call=call, sink=sink, item_timeout=60, gate=_S.ProviderGate(min_gap=0)), 0.3)
    _aio.run(go())
    assert [r["id"] for r in sink] == ["a"]
    full = _ev.account_for_all([{"id": "a"}, {"id": "b"}], sink, inflight=["b"])
    s = _ev.summarize(full, 0, "job_timeout")
    assert s["total"] == 2 and s["aborted"] == "job_timeout" and s["not_evaluated"] == 1 and s["not_evaluated_ids"] == ["b"]


def test_provider_failures_really_wait_out_the_cooldown_and_never_become_read():
    import time as _t
    stamps = []
    async def call(text, feedback):
        stamps.append(_t.monotonic())
        raise _S.AiProviderError("provider_error", transient=True)
    g = _S.ProviderGate(min_gap=0, cooldowns=(0.2, 0.2, 0.2))
    out = _aio.run(_S.read_single_truth("Long BTC entry 100 sl 90 tp 120", call, max_reasks=0, provider_retries=2, provider_backoff=(0, 0), deadline=10, gate=g))
    assert out.status == "PENDING" and len(stamps) == 3
    assert stamps[1] - stamps[0] >= 0.18 and stamps[2] - stamps[1] >= 0.18      # the second and third calls waited the cooldown


def test_insufficient_budget_is_pending_cooldown_exceeds_deadline():
    async def call(text, feedback):
        raise _S.AiProviderError("429", transient=True)
    g = _S.ProviderGate(min_gap=0, cooldowns=(100.0,))
    out = _aio.run(_S.read_single_truth("Long BTC entry 100 sl 90 tp 120", call, provider_retries=2, provider_backoff=(0, 0), deadline=1.0, gate=g))
    assert out.status == "PENDING" and out.error == "cooldown_exceeds_deadline"


def test_failure_during_another_callers_sleep_extends_the_wait_for_everyone():
    import time as _t
    g = _S.ProviderGate(min_gap=0.05, cooldowns=(0.3,))
    g.failed()                                    # cooldown 0.3s now running
    woke = []
    async def waiter(name):
        assert await g.wait(5.0)
        woke.append((name, _t.monotonic()))
    async def go():
        t0 = _t.monotonic()
        a = _aio.create_task(waiter("a"))
        b = _aio.create_task(waiter("b"))
        await _aio.sleep(0.1)
        g.failed(retry_after=0.5)                 # another call fails while both waiters sleep: cooldown extends
        await _aio.gather(a, b)
        return t0
    t0 = _aio.run(go())
    assert min(t for _, t in woke) - t0 >= 0.55   # nobody woke at the original 0.3s
    ts = sorted(t for _, t in woke)
    assert ts[1] - ts[0] >= 0.04                  # and the min gap still separates the two calls


def test_a_shorter_cooldown_never_lowers_a_longer_one():
    g = _S.ProviderGate(min_gap=0.0, cooldowns=(0.05,))
    g.failed(retry_after=50.0)
    before = g._next_at
    g.failed()                                    # a shorter cooldown must not shorten the longer one
    assert g._next_at >= before


class _Resp:
    def __init__(self, code, headers=None):
        self.status_code, self.headers = code, headers or {}


class _Client:
    def __init__(self, resp):
        self.resp = resp
    async def post(self, url, json=None):
        return self.resp
    async def aclose(self):
        pass


def _reader_error(code, headers, monkeypatch):
    monkeypatch.setenv("AI_SERVICE_URL", "http://ai/ai/parse")
    with _pt.raises(_S.AiProviderError) as ei:
        _aio.run(_ev.call_reader("text", None, client=_Client(_Resp(code, headers))))
    return ei.value


def test_retry_after_header_is_honored_without_shortening_server_cooldown(monkeypatch):
    assert _reader_error(429, {"retry-after": "7"}, monkeypatch).retry_after == 7.0
    assert _reader_error(429, {"retry-after": "9999"}, monkeypatch).retry_after == 9999.0
    assert _reader_error(429, {}, monkeypatch).retry_after is None
    assert _reader_error(429, {"retry-after": "soon"}, monkeypatch).retry_after is None


def test_every_input_id_is_accounted_for_over_cap_and_in_flight():
    items = [{"id": str(i), "text": "hello there friend"} for i in range(_ev.MAX_ITEMS + 2)]
    done = [{"id": "0", "status": "READ", "attempts": 1, "failures": [], "reading": None, "error": None}]
    rows = _ev.account_for_all(items, done, inflight=["1"])
    assert [r["id"] for r in rows] == [i["id"] for i in items]
    by = {r["id"]: r for r in rows}
    assert by["0"]["status"] == "READ" and by["1"]["error"] == "in_flight" and by["2"]["error"] == "not_reached"
    assert by[str(_ev.MAX_ITEMS)]["error"] == "over_cap" and by[str(_ev.MAX_ITEMS + 1)]["status"] == "NOT_EVALUATED"
    s = _ev.summarize(rows, 2, "job_timeout")
    assert s["not_evaluated"] == len(items) - 1 and s["not_evaluated_ids"][0] == "1"


def test_journal_is_private_holds_no_source_text_and_survives_the_run(tmp_path):
    async def call(text, feedback):
        return {"message_kind": "NOT_SIGNAL"}
    path = _ev.open_journal(str(tmp_path / "j"))
    out = _aio.run(_ev.evaluate([{"id": "a", "text": "SECRET-SOURCE-TEXT hello"}], ai_call=call, journal=path, gate=_S.ProviderGate(min_gap=0)))
    import os, json
    assert oct(os.stat(path).st_mode & 0o777) == "0o600" and oct(os.stat(os.path.dirname(path)).st_mode & 0o777) == "0o700"
    body = open(path).read()
    assert "SECRET-SOURCE-TEXT" not in body and json.loads(body.splitlines()[-1])["id"] == "a"


def test_duplicate_input_ids_are_rejected():
    async def call(text, feedback):
        return {"message_kind": "NOT_SIGNAL"}
    items = [{"id": "x", "text": "hello there friend"}, {"id": "x", "text": "another message here"}]
    assert _ev.duplicate_ids(items) == ["x"]
    with _pt.raises(ValueError):
        _aio.run(_ev.evaluate(items, ai_call=call))


def test_journal_header_lists_ordered_ids_and_name_is_unique(tmp_path):
    import json
    a = _ev.open_journal(str(tmp_path / "j"), ids=["b", "a", "c"])
    b = _ev.open_journal(str(tmp_path / "j"), ids=["b"])
    assert a != b
    assert json.loads(open(a).readline()) == {"header": True, "input_ids": ["b", "a", "c"]}


def test_running_out_of_caller_budget_does_not_cool_the_gate(monkeypatch):
    async def call(text, feedback):
        await _aio.sleep(5)
    g = _S.ProviderGate(min_gap=0, cooldowns=(50.0,))
    out = _aio.run(_S.read_single_truth("Long BTC entry 100 sl 90 tp 120", call, max_reasks=0, provider_retries=0, deadline=0.2, gate=g))
    assert out.status == "PENDING" and g.wait_needed() == 0
    monkeypatch.setattr(_S, "CALL_LIMIT", 0.1)
    g2 = _S.ProviderGate(min_gap=0, cooldowns=(50.0,))
    out = _aio.run(_S.read_single_truth("Long BTC entry 100 sl 90 tp 120", call, max_reasks=0, provider_retries=0, deadline=1000.0, gate=g2))
    assert out.status == "PENDING" and g2.wait_needed() > 40          # a real full-call timeout does cool the gate


def test_http_200_provider_error_is_a_transient_provider_error(monkeypatch):
    class R:
        status_code, headers = 200, {}
        def json(self):
            return {"status": "provider_error"}
    monkeypatch.setenv("AI_SERVICE_URL", "http://ai/ai/parse")
    with _pt.raises(_S.AiProviderError) as ei:
        _aio.run(_ev.call_reader("text", None, client=_Client(R())))
    assert ei.value.transient is True
