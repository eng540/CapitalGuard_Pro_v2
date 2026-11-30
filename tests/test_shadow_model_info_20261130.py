import asyncio
from types import SimpleNamespace

from capitalguard.application.services import historical_ai_shadow as sh
from capitalguard.application.services import historical_ai_routing as rt

LOCAL = SimpleNamespace(parse_status="UNPARSED", data={}, parser_path="local")
REPLY = {"status": "success", "parser_path_used": "llm", "model_info": {"provider": "nvidia", "model": "m1", "route": "r1"},
         "data": {"asset": "ETHUSDT", "side": "LONG", "entry": "2450", "stop_loss": "2380",
                  "targets": [{"price": "2520", "close_percent": 50.0}, {"price": "2600", "close_percent": 50.0}]}}


def test_shadow_record_carries_model_info_from_reply():
    async def call(text):
        return REPLY
    rec = asyncio.run(sh.run_shadow(LOCAL, "ETHUSDT long entry 2450 stop 2380 tp 2520 2600", call, retry_delays=()))
    assert rec["model_info"] == {"provider": "nvidia", "model": "m1", "route": "r1"}


def test_shadow_record_model_info_none_when_service_gives_none():
    async def call(text):
        return {k: v for k, v in REPLY.items() if k != "model_info"}
    rec = asyncio.run(sh.run_shadow(LOCAL, "ETHUSDT long entry 2450 stop 2380 tp 2520 2600", call, retry_delays=()))
    assert rec["model_info"] is None


def test_http_call_sends_ai_only_only_when_asked(monkeypatch):
    import httpx
    sent = []

    class C:
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def post(self, url, json=None, timeout=None):
            sent.append(json)
            return httpx.Response(200, json={"status": "error"})
    monkeypatch.setattr(httpx, "AsyncClient", lambda: C())
    asyncio.run(rt.make_http_ai_call("http://x", 1)("hello world"))
    asyncio.run(rt.make_http_ai_call("http://x", 1, ai_only=True)("hello world"))
    assert "ai_only" not in sent[0] and sent[1]["ai_only"] is True
