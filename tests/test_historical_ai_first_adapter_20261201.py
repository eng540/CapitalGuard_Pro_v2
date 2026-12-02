"""An AI-first reading whose every price is found in the message text is consumed; anything else names why not."""
import asyncio
from types import SimpleNamespace

from capitalguard.application.services import historical_ai_routing as r
from capitalguard.application.services.historical_ai_first_adapter import adapt, blockers, review_reason_lines, stated_market
from capitalguard.application.services.historical_ai_shadow import live_record
from capitalguard.application.services.historical_parser_service import HistoricalParserService
from capitalguard.application.services.parsing_service import ParsingService
from capitalguard.infrastructure.db.repository import ParsingRepository

PARSER = HistoricalParserService(ParsingService(ParsingRepository))
BTC = ("#BTC Long Setup\nEntry zone: $64.5k – $62.5k\nTP1 $65.9k, TP2 $67.7k, TP3 $69.3k, TP4 $71.3k, TP5 $74.2k\n"
       "Invalidation: 4H close below $62k\n@cryptosignals")
FET = "FETUSDT LONG SPOT\nEntry: 0.151\nSL: 0.140\nTP1: 0.16\nTP2: 0.17"
XRP = "XRP LONG\nEntry 1\nTargets soon"


def _rec(text, reply):
    local = PARSER.parse(text)

    async def ai(_):
        return reply

    d = asyncio.run(r.route_text_ai_first(local, text, ai))
    return live_record(d, text, local, None)


def _reply(asset, side, entry, sl, tps, pcts):
    return {"status": "success", "data": {"asset": asset, "side": side, "entry": entry, "stop_loss": sl,
            "targets": [{"price": p, "close_percent": c} for p, c in zip(tps, pcts)]}}


def test_btc_k_suffix_text_is_consumed_with_allocation_assumption_only():
    rec = _rec(BTC, _reply("BTCUSDT", "LONG", 64500, 62000, [65900, 67700, 69300, 71300, 74200], [0, 0, 0, 0, 100]))
    assert blockers(rec, BTC) == []
    out = adapt(rec, BTC)
    assert out["reading"]["entry"] == "64500" and out["reading"]["stop_loss"] == "62000"
    assert out["reading"]["targets"] == ["65900", "67700", "69300", "71300", "74200"]
    assert all(t["pct"] is None for t in out["reading"]["target_levels"])  # model allocations are never values
    assert out["needs_review"] is False and out["assumptions"] == ["TARGET_ALLOCATION_DEFAULT"]


def test_changed_text_is_not_consumed():
    rec = _rec(FET, _reply("FETUSDT", "LONG", 0.151, 0.14, [0.16, 0.17], [50, 50]))
    assert adapt(rec, FET + " edited") is None
    assert ("SOURCE_CHANGED", "text") in blockers(rec, FET + " edited")


def test_fet_spot_is_consumed_and_market_is_spot():
    rec = _rec(FET, _reply("FETUSDT", "LONG", 0.151, 0.14, [0.16, 0.17], [50, 50]))
    out = adapt(rec, FET)
    assert out is not None and out["reading"]["market"] == "SPOT"
    assert stated_market("BTC long entry 1") is None


def test_incomplete_reading_is_not_consumed_and_names_the_fields():
    rec = _rec(XRP, _reply("XRPUSDT", "LONG", 1, None, [], []))
    assert adapt(rec, XRP) is None
    assert review_reason_lines(rec, XRP)


def test_price_not_in_text_is_not_consumed():
    rec = _rec(FET, _reply("FETUSDT", "LONG", 0.151, 0.14, [0.16, 0.19], [50, 50]))
    assert adapt(rec, FET) is None


def test_geometry_wrong_for_side_is_not_consumed():
    text = "FETUSDT LONG\nEntry: 0.151\nSL: 0.17\nTP1: 0.16"
    rec = _rec(text, _reply("FETUSDT", "LONG", 0.151, 0.17, [0.16], [100]))
    assert adapt(rec, text) is None


def test_end_to_end_ai_first_reading_becomes_a_replayed_signal_without_rules_projection(db_session, monkeypatch):
    """The path that used to stay 'staged' for ever: rules cannot read the text, the verified AI reading can."""
    from datetime import timedelta
    from sqlalchemy import select
    from capitalguard.application.services.historical_forwarding_service import HistoricalForwardingService
    from capitalguard.application.services.historical_semantic_materialization_service import HistoricalSemanticMaterializationService
    from capitalguard.infrastructure.db.models import HistoricalSignal, Recommendation, UserTrade
    from tests.test_historical_forwarding_auto_progression import SOURCE_TIME, FakeProvider, _auto_batch, _candles

    from capitalguard.config import settings
    monkeypatch.setattr(settings, "HISTORICAL_ASSUMED_MARKET_REPLAY_ENABLED", True)
    text = "FETUSDT LONG\nEntry: 100\nSL: 90\nTP1: 110\nTP2: 120"
    batch, receipt, revision, _ = _auto_batch(db_session, raw_text=text)
    record = _rec(text, _reply("FETUSDT", "LONG", 100, 90, [110, 120], [50, 50]))
    assert adapt(record, text) is not None
    receipt.metadata_json = {**(receipt.metadata_json or {}), "ai_routing": record}
    db_session.flush()
    HistoricalSemanticMaterializationService().materialize_revision(db_session, revision_id=revision.id)
    result = HistoricalForwardingService().auto_progress_canonical_batch(
        db_session, batch_id=batch.id, replay_end=SOURCE_TIME + timedelta(minutes=10), limit=3, provider=FakeProvider(_candles(high=111)))
    assert result["progressed"] == 1 and result["failed"] == 0 and result["items"][0]["status"] == "REPLAYED"
    assert len(db_session.execute(select(HistoricalSignal)).scalars().all()) == 1
    assert db_session.execute(select(Recommendation)).scalars().all() == [] and db_session.execute(select(UserTrade)).scalars().all() == []


def test_shadow_record_is_consumed_under_the_same_strict_rules():
    rec = _rec(FET, _reply("FETUSDT", "LONG", 0.151, 0.14, [0.16, 0.17], [50, 50]))
    rec = {k: v for k, v in rec.items() if k not in ("gate", "needs_review")}
    rec["mode"] = "SHADOW"
    assert adapt(rec, FET) is not None
    assert adapt(rec, FET + " edited") is None
    bad = _rec(FET, _reply("FETUSDT", "LONG", 0.151, 0.14, [0.16, 0.19], [50, 50]))
    bad = {k: v for k, v in bad.items() if k not in ("gate", "needs_review")}
    bad["mode"] = "SHADOW"
    assert adapt(bad, FET) is None


def test_other_modes_are_never_consumed():
    rec = _rec(FET, _reply("FETUSDT", "LONG", 0.151, 0.14, [0.16, 0.17], [50, 50]))
    for mode in ("OFF", "SINGLE_TRUTH", None):
        assert adapt(dict(rec, mode=mode), FET) is None


def test_source_stated_allocations_stay_on_the_text_path():
    text = "FETUSDT LONG\nEntry: 0.151\nSL: 0.14\nTP1: 0.16 30%\nTP2: 0.17 70%"
    rec = _rec(text, _reply("FETUSDT", "LONG", 0.151, 0.14, [0.16, 0.17], [30, 70]))
    assert adapt(rec, text) is None


def test_shadow_record_arriving_after_staging_rebuilds_the_projection_so_the_gate_passes(db_session, monkeypatch):
    from contextlib import contextmanager
    from datetime import timedelta
    from capitalguard.application.services.historical_forwarding_service import HistoricalForwardingService
    from capitalguard.config import settings
    from capitalguard.interfaces.telegram import historical_forwarding_handler as h
    from tests.test_historical_forwarding_auto_progression import SOURCE_TIME, FakeProvider, _auto_batch, _candles

    monkeypatch.setattr(settings, "HISTORICAL_ASSUMED_MARKET_REPLAY_ENABLED", True)
    text = "FETUSDT\nlong zone\nstop below\ntargets"  # the rules reading cannot complete this text
    text = "FETUSDT LONG\nEntry: 100\nSL: 90\nTP1: 110\nTP2: 120"
    batch, receipt, revision, projection = _auto_batch(db_session, raw_text=text)

    @contextmanager
    def scope():
        yield db_session

    monkeypatch.setattr(h, "session_scope", scope)
    assert h._rematerialize_after_shadow(receipt.id) == "NOT_QUALIFIED"  # no record yet: nothing changes
    record = _rec(text, _reply("FETUSDT", "LONG", 100, 90, [110, 120], [50, 50]))
    record = {k: v for k, v in record.items() if k not in ("gate", "needs_review")}
    record["mode"] = "SHADOW"
    receipt.metadata_json = {**(receipt.metadata_json or {}), "ai_routing": record}
    db_session.flush()
    assert h._rematerialize_after_shadow(receipt.id) == "REMATERIALIZED"
    result = HistoricalForwardingService().auto_progress_canonical_batch(
        db_session, batch_id=batch.id, replay_end=SOURCE_TIME + timedelta(minutes=10), limit=3, provider=FakeProvider(_candles(high=111)))
    assert result["progressed"] == 1 and result["items"][0]["status"] == "REPLAYED"


import pytest as _pt


@_pt.fixture(autouse=True)
def _legacy_local_authority(monkeypatch):
    """These tests pin the legacy local-authority behaviour, now behind HISTORICAL_LOCAL_AUTHORITY (default off)."""
    monkeypatch.setenv("HISTORICAL_LOCAL_AUTHORITY", "1")


AR = "العملة: #AR/USDT\nالدخول: 32.7\nهدف 1: 36\nهدف 2: 43\nهدف 3: 50\nوقف الخسارة : 31.7"


def test_direction_from_price_order_needs_no_side_word_and_is_consumed_without_review():
    rec = _rec(AR, _reply("ARUSDT", "LONG", 32.7, 31.7, [36, 43, 50], [0, 0, 0]))
    assert blockers(rec, AR) == []
    out = adapt(rec, AR)
    assert out is not None and out["reading"]["side"] == "LONG" and out["needs_review"] is False


def test_prices_that_contradict_the_side_stay_blocked_even_without_a_side_word():
    rec = _rec(AR, _reply("ARUSDT", "SHORT", 32.7, 31.7, [36, 43, 50], [0, 0, 0]))
    assert blockers(rec, AR) and adapt(rec, AR) is None  # contradiction is refused upstream (AI_INCONSISTENT_DATA)
    rec2 = _rec(AR, _reply("ARUSDT", "LONG", 32.7, 34.0, [36, 43, 50], [0, 0, 0]))
    assert blockers(rec2, AR) and adapt(rec2, AR) is None
