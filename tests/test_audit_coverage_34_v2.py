"""Plan 3.4 v2: audit coverage — partial readings kept end to end, long
quota rests skipped, price wait separated from readers, counts by layer."""
import asyncio
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ai_service"))

from main import _serialize_data_for_response  # noqa: E402
from schemas import ParsedDataResponse  # noqa: E402
from services.llm_parser import _classify_llm_output  # noqa: E402
from services.provider_router import ProviderRoute, ProviderRouter  # noqa: E402

from capitalguard.application.services.channel_audit_service import (  # noqa: E402
    _SettlementQueue, _summarize)
from capitalguard.application.services.historical_ai_routing import (  # noqa: E402
    NO_LOCAL, _hydrate, route_text_ai_first)
from capitalguard.application.services.historical_single_truth import (  # noqa: E402
    route_text_single_truth)


def _route(name, priority=10):
    return ProviderRoute("openrouter", name, "https://openrouter.ai/api/v1/chat/completions",
                         "k", "openai", frozenset({"text"}), priority, name)


# --- 1. partial reading end to end -------------------------------------

def test_serialize_partial_no_invented_zero_target_position_kept():
    out = _serialize_data_for_response({
        "asset": None, "side": None, "entry": "100", "stop_loss": "90",
        "targets": [{"price": "110"}, {"price": None}, {"price": "130"}]})
    parsed = ParsedDataResponse(**out)
    assert parsed.asset is None and parsed.side is None
    assert [t.price for t in parsed.targets] == ["110", None, "130"]  # TP2 absent, TP3 not renumbered
    assert set(parsed.partial_reasons) == {"asset_missing", "direction_missing", "target_price_missing"}


def test_llm_output_conflicting_side_and_priceless_target_is_partial_not_malformed():
    verdict, data = _classify_llm_output(
        '{"asset":"BTCUSDT","side":"LONG SHORT","entry":100,"stop_loss":90,'
        '"targets":[{"price":110},{"price":null},{"price":130}],"message_kind":"SIGNAL"}')
    assert verdict == "ok"
    assert data["side"] is None and data["side_conflict"] is True
    assert [t["price"] for t in data["targets"]] == [110, None, 130] or \
        [str(t["price"]) if t["price"] is not None else None for t in data["targets"]] == ["110", None, "130"]
    assert "direction_conflicting" in data["partial_reasons"]


@pytest.mark.parametrize("raw,reason", [
    ({"asset": "BTCUSDT", "side": None, "entry": "100", "stop_loss": "90",
      "targets": [{"price": "110"}]}, "direction_missing"),
    ({"asset": "BTCUSDT", "side": None, "side_conflict": True, "entry": "100",
      "stop_loss": "90", "targets": [{"price": "110"}]}, "direction_conflicting"),
    ({"asset": None, "side": "LONG", "entry": "100", "stop_loss": "90",
      "targets": [{"price": "110"}]}, "asset_missing"),
    ({"asset": "BTCUSDT", "side": "LONG", "entry": "100", "stop_loss": "90",
      "targets": [{"price": "110"}, {"price": None}, {"price": "130"}]}, "target_price_missing"),
])
def test_hydrate_keeps_partial_with_named_reason(raw, reason):
    out = _hydrate(raw)
    assert out is not None and reason in out["partial_reasons"]
    if reason == "target_price_missing":
        assert [str(t["price"]) if t["price"] is not None else None for t in out["targets"]] == ["110", None, "130"]


async def _reply(data):
    async def call(text):
        return {"status": "success", "data": data}
    return call


@pytest.mark.asyncio
async def test_message_kind_conflict_with_plan_stays_named_not_excluded():
    call = await _reply({"asset": "BTCUSDT", "side": "LONG", "entry": "100", "stop_loss": "90",
                         "targets": [{"price": "110"}], "message_kind": "UPDATE"})
    decision = await route_text_ai_first(NO_LOCAL, "BTC long entry 100 sl 90 tp 110", call)
    assert decision.failure_class == "MESSAGE_KIND_PLAN_CONFLICT"
    assert "message_kind_plan_conflict" in decision.data["partial_reasons"]


@pytest.mark.asyncio
async def test_message_kind_without_plan_excluded_named():
    call = await _reply({"asset": "BTCUSDT", "side": "LONG", "entry": None, "stop_loss": None,
                         "targets": [], "message_kind": "ANALYSIS"})
    decision = await route_text_ai_first(NO_LOCAL, "BTC analysis", call)
    assert decision.outcome == "NON_SIGNAL"
    assert decision.data["excluded_reason"] == "MESSAGE_KIND_ANALYSIS_NO_PLAN"


def _st_reply(kind="SIGNAL", side="LONG", targets=None):
    return {"message_kind": kind,
            "asset": {"value": "BTC", "evidence": "#BTC"},
            "side": {"value": side, "source": "STATED" if side else "NONE",
                     "evidence": "Long" if side else ""},
            "entry_kind": "SINGLE",
            "entries": [{"price": "100", "evidence": "Entry 100"}],
            "stop_loss": {"value": "90", "evidence": "SL 90"},
            "targets": targets if targets is not None else
            [{"price": "110", "evidence": "TP1 110"}, {"price": None, "evidence": "TP2"},
             {"price": "130", "evidence": "TP3 130"}],
            "market": {"value": "FUTURES", "evidence": "Futures"},
            "leverage": {"value": None, "evidence": ""}}


@pytest.mark.asyncio
async def test_single_truth_priceless_target_position_and_reason_kept():
    async def call(text, feedback=None):
        return _st_reply()
    decision, record = await route_text_single_truth(
        "#BTC Long Futures Entry 100 SL 90 TP1 110 TP2 TP3 130", call, max_reasks=0)
    assert [str(t["price"]) if t["price"] is not None else None
            for t in decision.data["targets"]] == ["110", None, "130"]
    assert "target_price_missing" in record["partial_reasons"]


@pytest.mark.asyncio
async def test_single_truth_failed_reread_keeps_saved_partial():
    calls = {"n": 0}

    async def call(text, feedback=None):
        calls["n"] += 1
        if calls["n"] == 1:
            return _st_reply(side=None)
        from capitalguard.application.services import single_truth_extraction as S
        raise S.AiProviderError("boom", transient=False)
    decision, record = await route_text_single_truth(
        "#BTC Futures Entry 100 SL 90 TP1 110 TP2 TP3 130", call, max_reasks=1)
    assert decision.outcome == "AI_PARSED"  # partial saved, not provider failure
    assert "direction_missing" in record["partial_reasons"]


@pytest.mark.asyncio
async def test_single_truth_update_with_plan_conflict_and_without_plan_excluded():
    async def conflict(text, feedback=None):
        return _st_reply(kind="UPDATE")
    decision, record = await route_text_single_truth(
        "#BTC Long Futures Entry 100 SL 90 TP1 110 TP2 TP3 130", conflict, max_reasks=0)
    assert decision.failure_class == "MESSAGE_KIND_PLAN_CONFLICT"
    assert "message_kind_plan_conflict" in record["partial_reasons"]

    async def no_plan(text, feedback=None):
        r = _st_reply(kind="UPDATE", targets=[])
        r["entries"] = []
        r["stop_loss"] = {"value": None, "evidence": ""}
        return r
    decision, record = await route_text_single_truth("#BTC update", no_plan, max_reasks=0)
    assert record["excluded_reason"] == "MESSAGE_KIND_UPDATE_NO_PLAN"


# --- 2. long quota rest skipped -----------------------------------------

def test_long_quota_rest_route_not_sent_to_until_rest_ends():
    router = ProviderRouter([_route("dead", 10), _route("live", 20)])
    dead, live = router.routes
    router.record_failure(dead, 429, retry_after=51_000)  # ~14h daily quota
    assert [r.route_name for r in router.routes_for("text")] == ["live"]
    assert router.resting_retry_after("text") > 50_000
    router._long_resting["dead"] = time.monotonic() - 1  # rest ended
    router._resting["dead"] = time.monotonic() - 1
    assert "dead" in [r.route_name for r in router.routes_for("text")]


def test_short_rest_demoted_not_skipped_and_recent_success_first():
    router = ProviderRouter([_route("a", 10), _route("b", 20)])
    a, b = router.routes
    router.record_failure(a, 429, retry_after=10)
    assert [r.route_name for r in router.routes_for("text")] == ["b", "a"]
    router2 = ProviderRouter([_route("a", 10), _route("b", 10)])  # same priority: recent success first
    router2.record_success(router2.routes[1])
    assert [r.route_name for r in router2.routes_for("text")] == ["b", "a"]


# --- 3. price wait separated, single writer, no late write --------------

@pytest.mark.asyncio
async def test_settlement_queue_readers_progress_single_writer_no_late_write():
    applied, gate = [], asyncio.Event()

    async def handler(item):
        if item == 0:
            await gate.wait()  # slow price fetch for the first post
        applied.append(item)
    queue = _SettlementQueue(handler, maxsize=10).start()
    # Readers hand off and keep classifying while settlement 0 waits.
    for i in range(5):
        assert await asyncio.wait_for(queue.submit(i), timeout=1)
    await asyncio.sleep(0.05)
    assert applied == []  # single writer still on the slow first item
    gate.set()
    await queue.close()
    assert applied == [0, 1, 2, 3, 4]  # count preserved, in order, no loss/dup
    assert await queue.submit(99) is False  # late completion never applied
    assert applied == [0, 1, 2, 3, 4] and queue.late == [99]


# --- 4. count layers separated ------------------------------------------

def test_summarize_layers_separated_partial_in_denominator():
    items = [
        {"state": "NON_AUDITABLE", "reason": "DIRECTION_MISSING", "ai_read_sends": 2},
        {"state": "EXCLUDED", "reason": "MESSAGE_KIND_UPDATE_NO_PLAN", "ai_read_sends": 1},
        {"state": "FULL_REPLAY", "reason": "CLOSED_TARGETS", "ai_read_sends": 1},
    ]
    out = _summarize(items, scope_complete=True)
    assert out["denominator"] == 2  # partial stays, proven exclusion leaves
    layers = out["count_layers"]
    assert layers["posts"] == {"unit": "post", "observed": 3, "denominator": 2,
                               "excluded": 1, "non_auditable": 1, "fully_replayed": 1, "pending": 0}
    assert layers["reader_requests"] == {"unit": "reader_send", "sends": 4, "posts_sent": 3}
    assert layers["route_attempts"] is None  # unknown, never summed or zeroed


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", ["reading", "final_reading"])
async def test_partial_reading_persisted_end_to_end_after_finished(tmp_path, shape):
    # Reviewer blocker 14835: a partial reading (direction missing, TP2
    # priceless) stays in the denominator AND its fields survive a fresh
    # DB read after FINISHED — not only the named reasons.
    from contextlib import contextmanager
    from datetime import datetime, timezone
    from types import SimpleNamespace

    from sqlalchemy import create_engine, select
    from sqlalchemy.orm import sessionmaker

    from capitalguard.application.services import channel_audit_service as audit
    from capitalguard.application.services.channel_audit_public_reader import (
        PublicChannelSnapshot, PublicPostSnapshot)
    from capitalguard.application.services.channel_audit_scope import PublicChannelSource
    from capitalguard.application.services.historical_ai_routing import AI_PARSED
    from capitalguard.infrastructure.db.models import (
        Base, HistoricalForwardReceipt, User)

    engine = create_engine(f"sqlite:///{tmp_path / 'audit34.sqlite'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)

    @contextmanager
    def sessions():
        with factory.begin() as session:
            yield session

    with sessions() as session:
        session.add(User(id=1, telegram_user_id=111))
        key = audit.reserve_public_audit(
            session, actor_id=1,
            source=PublicChannelSource.from_input("https://t.me/arabic_test")).id

    at = datetime(2024, 4, 3, 12, tzinfo=timezone.utc)
    raw = "BTCUSDT دخول 100 وقف 90 هدف 110 هدف هدف 130"

    def snapshot(source, *, on_progress, limits=None):
        return PublicChannelSnapshot(source, datetime.now(timezone.utc),
                                     (PublicPostSnapshot(21, at, raw, False, False),), 1, False)

    _reading = {"asset": "BTCUSDT", "side": None, "entry": "100",
                "stop_loss": "90", "market": "FUTURES",
                "targets": (["110", None, "130"] if shape == "reading" else
                            [{"price": "110"}, {"price": None}, {"price": "130"}])}
    record = {"mode": "SINGLE_TRUTH" if shape == "reading" else "AI_FIRST",
              "needs_review": True,
              "partial_reasons": ["direction_missing", "target_price_missing"],
              shape: _reading}

    async def extractor(_text, _actor):
        decision = SimpleNamespace(outcome=AI_PARSED, failure_class=None,
                                   data={"partial_reasons": list(record["partial_reasons"])})
        return decision, dict(record)

    await audit.execute_public_audit(key, sessions=sessions, read_source=snapshot,
                                     extractor=extractor)
    with sessions() as session:  # fresh session: what actually persisted
        saved = audit.public_audit_status(session, actor_id=1, audit_id=key)
        assert saved["phase"] == "FINISHED"
        assert saved["report"]["denominator"] == 1
        assert saved["report"]["fully_replayed"] == 0
        receipt = session.scalars(select(HistoricalForwardReceipt)).one()
        meta = receipt.metadata_json or {}
        assert meta["ai_routing"][shape]["targets"]
        item = meta["channel_audit_item"]
        assert item["targets"] == ["110", None, "130"]  # TP2 absent, TP3 not renumbered
        assert item["asset"] == "BTCUSDT" and item["side"] is None
        assert set(item["partial_reasons"]) == {"direction_missing", "target_price_missing"}
