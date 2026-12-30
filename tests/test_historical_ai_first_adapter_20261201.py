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
    local = PARSER.evidence(text)

    async def ai(_):
        return reply

    d = asyncio.run(r.route_text_ai_first(local, text, ai))
    return live_record(d, text, local, None)


def _reply(asset, side, entry, sl, tps, pcts, market=None):
    data = {"asset": asset, "side": side, "entry": entry, "stop_loss": sl,
            "targets": [{"price": p, "close_percent": c} for p, c in zip(tps, pcts)]}
    if market:
        data["market"] = market
    return {"status": "success", "data": data}


def test_btc_k_suffix_text_is_consumed_without_blockers():
    rec = _rec(BTC, _reply("BTCUSDT", "LONG", 64500, 62000, [65900, 67700, 69300, 71300, 74200], [0, 0, 0, 0, 100]))
    assert blockers(rec, BTC) == []
    out = adapt(rec, BTC)
    assert out["reading"]["entry"] == "64500" and out["reading"]["stop_loss"] == "62000"
    assert out["reading"]["targets"] == ["65900", "67700", "69300", "71300", "74200"]
    assert all(t["pct"] is None for t in out["reading"]["target_levels"])  # model allocations are never values
    assert out["needs_review"] is False


def test_changed_text_is_not_consumed():
    rec = _rec(FET, _reply("FETUSDT", "LONG", 0.151, 0.14, [0.16, 0.17], [50, 50]))
    assert adapt(rec, FET + " edited") is None
    assert ("SOURCE_CHANGED", "text") in blockers(rec, FET + " edited")


def test_fet_spot_is_consumed_and_market_is_spot():
    # Spot is consumed from the AI reading itself, never from a word template.
    rec = _rec(FET, _reply("FETUSDT", "LONG", 0.151, 0.14, [0.16, 0.17], [50, 50], market="SPOT"))
    out = adapt(rec, FET)
    assert out is not None and out["reading"]["market"] == "SPOT"
    assert stated_market("BTC long entry 1") is None


def test_incomplete_reading_is_not_consumed_and_names_the_fields():
    rec = _rec(XRP, _reply("XRPUSDT", "LONG", 1, None, [], []))
    assert adapt(rec, XRP) is None
    assert review_reason_lines(rec, XRP)


def test_price_not_in_text_is_provisional_and_labelled():
    # Gate flag-only regime (owner 50542858/59996907): a complete reading with a price the text does not carry is
    # consumed provisionally with the unverified field named, never silently clean and never dropped.
    # The reading carries SPOT as the text states it; a stated market absent
    # from the reading is the MARKET_NOT_CARRIED hold, not provisional.
    rec = _rec(FET, _reply("FETUSDT", "LONG", 0.151, 0.14, [0.16, 0.19], [50, 50], market="SPOT"))
    out = adapt(rec, FET)
    assert out is not None and out["needs_review"] is True and out["provisional"] is True
    assert any("الأهداف" in line for line in out["reasons"])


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
    svc = HistoricalForwardingService()
    svc._auto_replay_interval = lambda start, end: "5m"   # this fixture's provider has only 5m candles (no adaptive adapters)
    result = svc.auto_progress_canonical_batch(
        db_session, batch_id=batch.id, replay_end=SOURCE_TIME + timedelta(minutes=10), limit=3, provider=FakeProvider(_candles(high=111)))
    assert result["progressed"] == 1 and result["failed"] == 0 and result["items"][0]["status"] == "REPLAYED"
    assert len(db_session.execute(select(HistoricalSignal)).scalars().all()) == 1
    assert db_session.execute(select(Recommendation)).scalars().all() == [] and db_session.execute(select(UserTrade)).scalars().all() == []


def test_shadow_record_is_consumed_under_the_same_strict_rules():
    rec = _rec(FET, _reply("FETUSDT", "LONG", 0.151, 0.14, [0.16, 0.17], [50, 50], market="SPOT"))
    rec = {k: v for k, v in rec.items() if k not in ("gate", "needs_review")}
    rec["mode"] = "SHADOW"
    assert adapt(rec, FET) is not None
    assert adapt(rec, FET + " edited") is None
    bad = _rec(FET, _reply("FETUSDT", "LONG", 0.151, 0.14, [0.16, 0.19], [50, 50], market="SPOT"))
    bad = {k: v for k, v in bad.items() if k not in ("gate", "needs_review")}
    bad["mode"] = "SHADOW"
    out = adapt(bad, FET)
    assert out is not None and out["needs_review"] is True  # unverified price: provisional, named, never clean


def test_other_modes_are_never_consumed():
    rec = _rec(FET, _reply("FETUSDT", "LONG", 0.151, 0.14, [0.16, 0.17], [50, 50]))
    for mode in ("OFF", "SINGLE_TRUTH", None):
        assert adapt(dict(rec, mode=mode), FET) is None


def test_source_stated_allocations_travel_with_the_reading():
    # 20261204: they used to step aside to the text path and the replay then said "closing distribution not stated".
    text = "FETUSDT LONG\nEntry: 0.151\nSL: 0.14\nTP1: 0.16 30%\nTP2: 0.17 70%"
    rec = _rec(text, _reply("FETUSDT", "LONG", 0.151, 0.14, [0.16, 0.17], [30, 70]))
    out = adapt(rec, text)
    assert out is not None and [l["pct"] for l in out["reading"]["target_levels"]] == ["30", "70"]  # AI-carried, bound to target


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
    assert h._rematerialize_after_read(receipt.id) == "NOT_QUALIFIED"  # no record yet: nothing changes
    record = _rec(text, _reply("FETUSDT", "LONG", 100, 90, [110, 120], [50, 50]))
    record = {k: v for k, v in record.items() if k not in ("gate", "needs_review")}
    record["mode"] = "SHADOW"
    receipt.metadata_json = {**(receipt.metadata_json or {}), "ai_routing": record}
    db_session.flush()
    assert h._rematerialize_after_read(receipt.id) == "REMATERIALIZED"
    svc = HistoricalForwardingService()
    svc._auto_replay_interval = lambda start, end: "5m"   # this fixture's provider has only 5m candles (no adaptive adapters)
    result = svc.auto_progress_canonical_batch(
        db_session, batch_id=batch.id, replay_end=SOURCE_TIME + timedelta(minutes=10), limit=3, provider=FakeProvider(_candles(high=111)))
    assert result["progressed"] == 1 and result["items"][0]["status"] == "REPLAYED"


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


def test_text_naming_the_opposite_side_blocks_a_price_order_direction():
    short_txt = "#AR SHORT\nالدخول: 32.7\nهدف 1: 36\nهدف 2: 43\nوقف الخسارة : 31.7"  # LONG-shaped prices, text says SHORT
    rec = _rec(short_txt, _reply("ARUSDT", "LONG", 32.7, 31.7, [36, 43], [0, 0]))
    assert blockers(rec, short_txt) and adapt(rec, short_txt) is None
    # the new check on its own (no upstream conflict): same valid record, text now also says SHORT
    from capitalguard.application.services.historical_ai_routing_record import raw_text_sha256
    good = _rec(AR, _reply("ARUSDT", "LONG", 32.7, 31.7, [36, 43, 50], [0, 0, 0]))
    assert blockers(good, AR) == []
    txt = AR + "\nSHORT"
    good["raw_text_sha256"] = raw_text_sha256(txt)
    assert ("SIDE_CONTRADICTS_TEXT", "side") in blockers(good, txt) and adapt(good, txt) is None
    ar_txt = "#AR شراء\nالدخول: 32.7\nهدف 1: 30\nهدف 2: 28\nوقف الخسارة : 34"  # SHORT-shaped prices, text says buy
    rec2 = _rec(ar_txt, _reply("ARUSDT", "SHORT", 32.7, 34, [30, 28], [0, 0]))
    assert blockers(rec2, ar_txt) and adapt(rec2, ar_txt) is None
    long_txt = "#AR LONG\nEntry 32.7\nTP1 30\nTP2 28\nSL 34"  # text LONG, prices SHORT-shaped, model LONG -> geometry
    rec3 = _rec(long_txt, _reply("ARUSDT", "LONG", 32.7, 34, [30, 28], [0, 0]))
    assert blockers(rec3, long_txt) and adapt(rec3, long_txt) is None


def test_short_price_order_without_side_or_market_word_never_becomes_spot_and_carries_internal_source_only():
    t = "#AR\nالدخول: 32.7\nهدف 1: 30\nهدف 2: 28\nوقف الخسارة : 34"
    rec = _rec(t, _reply("ARUSDT", "SHORT", 32.7, 34, [30, 28], [0, 0]))
    out = adapt(rec, t)
    assert out is not None and out["reading"]["side"] == "SHORT"
    assert out["reading"]["market"] is None  # the policy default (futures, labelled) applies; never SPOT
    assert out["side_source"] == "PRICE_ORDER" and out["needs_review"] is False and out["reasons"] == []
    assert out["entry_note"] is None and "assumptions" in out and "SIDE" not in "".join(map(str, out["assumptions"]))
    stated = adapt(_rec(FET, _reply("FETUSDT", "LONG", 0.151, 0.14, [0.16, 0.17], [50, 50], market="SPOT")), FET)
    assert stated["side_source"] == "STATED"


def test_entry_range_without_side_word_and_target_equal_to_entry():
    rng = "#AR\nEntry zone: 32.7 - 32.0\nTP1 36\nTP2 43\nSL 31.7"
    assert adapt(_rec(rng, _reply("ARUSDT", "LONG", 32.7, 31.7, [36, 43], [0, 0])), rng) is not None
    eq = "#AR\nEntry 32.7\nTP1 32.7\nTP2 43\nSL 31.7"
    rec = _rec(eq, _reply("ARUSDT", "LONG", 32.7, 31.7, [32.7, 43], [0, 0]))
    assert blockers(rec, eq) and adapt(rec, eq) is None


def test_model_side_none_is_refused_never_inferred_by_the_adapter():
    t = "#AR\nالدخول: 32.7\nهدف 1: 36\nوقف الخسارة : 31.7"
    rec = _rec(t, _reply("ARUSDT", None, 32.7, 31.7, [36], [0]))
    assert blockers(rec, t) and adapt(rec, t) is None  # a missing side stays MISSING; only a model-stated side is checked against the prices


def test_adapter_market_none_resolves_to_futures_never_spot(monkeypatch):
    from capitalguard.application.services import historical_single_truth as H
    from capitalguard.config import settings
    monkeypatch.setattr(settings, "HISTORICAL_ASSUMED_MARKET_REPLAY_ENABLED", True, raising=False)
    t = "#AR\nالدخول: 32.7\nهدف 1: 30\nهدف 2: 28\nوقف الخسارة : 34"
    out = adapt(_rec(t, _reply("ARUSDT", "SHORT", 32.7, 34, [30, 28], [0, 0])), t)
    assert out["reading"]["market"] is None and H.assumed_market(out["reading"]["market"]) == "FUTURES"


def test_text_post_with_a_chart_image_uses_its_ai_reading_not_image_conflicts(db_session, monkeypatch):
    """Live finding 2026-12-03: every post with an attached chart skipped the AI record and was blocked by image candidates."""
    from capitalguard.application.services.historical_semantic_materialization_service import HistoricalSemanticMaterializationService
    from tests.test_historical_forwarding_auto_progression import _auto_batch
    from capitalguard.config import settings
    monkeypatch.setattr(settings, "HISTORICAL_ASSUMED_MARKET_REPLAY_ENABLED", True)
    text = "FETUSDT LONG\nEntry: 100\nSL: 90\nTP1: 110\nTP2: 120"
    batch, receipt, revision, _ = _auto_batch(db_session, raw_text=text)
    record = _rec(text, _reply("FETUSDT", "LONG", 100, 90, [110, 120], [50, 50]))
    receipt.metadata_json = {**(receipt.metadata_json or {}), "ai_routing": record}
    db_session.flush()
    image = {"status": "success", "parser_path_used": "test", "data": {"asset": "FETUSDT", "side": "LONG", "entry": "101", "stop_loss": "90", "targets": ["110", "120"]}}
    projection = HistoricalSemanticMaterializationService().materialize_revision(db_session, revision_id=revision.id, image_result=image)
    assert projection["status"] == "SUCCESS" and not projection.get("conflicting_fields")
    assert float(projection["canonical"]["entry"]) == 100.0


def test_image_only_post_with_an_empty_record_keeps_the_image_candidates(db_session):
    from capitalguard.application.services.historical_semantic_materialization_service import HistoricalSemanticMaterializationService
    from tests.test_historical_forwarding_auto_progression import _auto_batch
    batch, receipt, revision, _ = _auto_batch(db_session, raw_text="see chart")
    receipt.metadata_json = {**(receipt.metadata_json or {}), "ai_routing": {"mode": "AI_FIRST", "needs_review": True}}
    db_session.flush()
    projection = HistoricalSemanticMaterializationService().materialize_revision(db_session, revision_id=revision.id, image_result={"status": "success", "data": {}})
    assert projection["status"] != "SUCCESS"


def _chart_post(db_session, monkeypatch, record_edit=None, image_asset="FETUSDT", image_side="LONG", tp2=120):
    from capitalguard.application.services.historical_semantic_materialization_service import HistoricalSemanticMaterializationService
    from tests.test_historical_forwarding_auto_progression import _auto_batch
    from capitalguard.config import settings
    monkeypatch.setattr(settings, "HISTORICAL_ASSUMED_MARKET_REPLAY_ENABLED", True)
    text = "FETUSDT LONG\nEntry: 100\nSL: 90\nTP1: 110\nTP2: 120"
    batch, receipt, revision, _ = _auto_batch(db_session, raw_text=text)
    record = _rec(text, _reply("FETUSDT", "LONG", 100, 90, [110, tp2], [50, 50]))
    if record_edit:
        record_edit(record)
    receipt.metadata_json = {**(receipt.metadata_json or {}), "ai_routing": record}
    db_session.flush()
    image = {"status": "success", "parser_path_used": "test", "data": {"asset": image_asset, "side": image_side, "entry": "100", "stop_loss": "90", "targets": ["110", "120"]}}
    return HistoricalSemanticMaterializationService().materialize_revision(db_session, revision_id=revision.id, image_result=image)


def test_image_asset_or_side_that_differs_from_the_text_is_recorded_by_name_and_the_reading_stays(db_session, monkeypatch):
    projection = _chart_post(db_session, monkeypatch, image_asset="ETHUSDT", image_side="SHORT")
    assert projection["canonical"]["asset"] == "FETUSDT" and projection["canonical"]["side"] == "LONG"
    assert projection["status"] == "SUCCESS"
    assert "asset" in projection.get("image_disagreement", [])



def test_provider_failure_record_names_only_the_failure_not_missing_fields():
    from capitalguard.application.services.historical_ai_first_adapter import blockers
    rec = {"mode": "AI_FIRST", "outcome": "PROVIDER_FAILURE", "failure_class": "AiProviderError", "needs_review": True,
           "unresolved_reasons": ["AiProviderError"], "contract": {"missing": ["asset", "side", "entry"], "conflicting": [], "fields": {}}}
    codes = {c for c, _ in blockers(rec)}
    assert "FAILURE" in codes and "OUTCOME" in codes and "MISSING" not in codes
